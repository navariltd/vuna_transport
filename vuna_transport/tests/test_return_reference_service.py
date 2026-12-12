"""Multi-source foundations cannot change existing return posting authority."""

import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_reference_service as service


class Row(SimpleNamespace):
	def get(self, field, default=None):
		return getattr(self, field, default)

	def set(self, field, value):
		setattr(self, field, value)

	def update(self, values):
		self.__dict__.update(values)
		return self

	def append(self, field, values):
		row = values if isinstance(values, Row) else Row(**values)
		getattr(self, field).append(row)
		return row

	def is_new(self):
		return self.get("__islocal", False)

	def reload(self):
		return self


class TestReturnReferences(unittest.TestCase):
	def setUp(self):
		self.movements = self.enterContext(
			patch("vuna_transport.services.execution.inspection_transfer_service._movements", return_value=[])
		)
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.DoesNotExistError = frappe.DoesNotExistError

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.company = self.enterContext(patch.object(service, "require_company_access"))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.item = Row(
			name="RRI-1",
			delivery_note_item="DNI-1",
			requested_return_qty=5,
			uom="Pcs",
			conversion_factor=1,
			received_qty=3,
			batch_no="BATCH",
			serial_no="",
		)
		self.request = Row(
			name="RR-1",
			company="Company",
			customer="Customer",
			return_context="Customer",
			delivery_note="DN-1",
			docstatus=1,
			status="Awaiting Inspection",
			modified="2026-10-01 10:00:00.000001",
			items=[self.item],
			source_documents=[],
			return_documents=[],
			save=Mock(),
		)
		self.note = Row(
			name="DN-1",
			doctype="Delivery Note",
			company="Company",
			customer="Customer",
			docstatus=1,
			is_return=0,
			posting_date="2026-10-01",
			items=[Row(name="DNI-1", item_code="MILK")],
		)
		self.docs = {("Delivery Note", "DN-1"): self.note}
		self.backlinks = {}
		self.metadata = {"Return Request Source": [], "Return Request Document": []}
		self.inserted = []
		self.framework.get_doc.side_effect = self.get_doc
		self.framework.get_all.side_effect = self.get_all
		self.framework.db.set_value.side_effect = self.set_value

	def get_doc(self, kind, name=None):
		if isinstance(kind, dict):
			values = kind
			row = Row(**values, name=f"META-{len(self.inserted) + 1}")

			def insert():
				self.inserted.append(row)
				self.metadata[row.doctype].append(row)
				return row

			row.db_insert = insert
			return row
		try:
			return self.docs[(kind, name)]
		except KeyError:
			raise frappe.DoesNotExistError(name) from None

	def get_all(self, kind, **kwargs):
		if kind in self.metadata:
			return self.metadata[kind]
		return self.backlinks.get(kind, [])

	def set_value(self, kind, name, values, **kwargs):
		rows = self.request.items if kind == "Return Request Item" else self.metadata[kind]
		next(row for row in rows if row.name == name).update(values)

	def add_note(self, name="DN-2", **values):
		note = copy.deepcopy(self.note)
		note.name = name
		note.items[0].name = f"{name}-ITEM"
		note.update(values)
		self.docs[("Delivery Note", name)] = note
		return note

	def select(self, *names, kind="Delivery Note"):
		self.request.source_documents = [Row(document_type=kind, source_document=name) for name in names]

	def test_legacy_source_remains_available_without_new_tables(self):
		self.assertEqual(service.source_keys(self.request), [("Delivery Note", "DN-1")])

	def test_manual_customer_sources_resolve_in_selection_order(self):
		second = self.add_note()
		self.select("DN-2", "DN-1")
		self.assertEqual(service.resolve_source_documents(self.request), [second, self.note])
		self.permission.assert_any_call(second, "read")
		self.company.assert_called_once_with("Company")

	def test_source_locks_follow_stable_order(self):
		self.add_note()
		self.select("DN-2", "DN-1")
		service.resolve_source_documents(self.request, lock=True)
		self.assertEqual(
			[call.args[1] for call in self.framework.db.get_value.call_args_list], ["DN-1", "DN-2"]
		)
		for call in self.framework.db.get_value.call_args_list:
			self.assertTrue(call.kwargs["for_update"])

	def test_duplicate_and_unsupported_sources_fail(self):
		for sources in (
			[Row(document_type="Delivery Note", source_document="DN-1")] * 2,
			[Row(document_type="User", source_document="Administrator")],
		):
			self.request.source_documents = sources
			with self.assertRaises(ValueError):
				service.resolve_source_documents(self.request)

	def test_cross_customer_company_draft_and_return_sources_fail(self):
		self.select("DN-1", "DN-2")
		for values in (
			{"customer": "Other"},
			{"company": "Other"},
			{"docstatus": 0},
			{"docstatus": 2},
			{"is_return": 1},
		):
			self.add_note(**values)
			with self.subTest(values=values), self.assertRaises(ValueError):
				service.resolve_source_documents(self.request)

	def test_company_permission_denial_precedes_source_reads(self):
		self.company.side_effect = frappe.PermissionError
		with self.assertRaises(frappe.PermissionError):
			service.resolve_source_documents(self.request)
		self.framework.get_doc.assert_not_called()

	def test_source_document_permission_is_required(self):
		self.permission.side_effect = frappe.PermissionError
		with self.assertRaises(frappe.PermissionError):
			service.resolve_source_documents(self.request, lock=True)
		self.framework.db.get_value.assert_not_called()

	def test_source_cancelled_while_waiting_for_lock_is_rejected(self):
		self.note.reload = lambda: self.note.set("docstatus", 2)
		with self.assertRaises(ValueError):
			service.resolve_source_documents(self.request, lock=True)

	def test_structured_source_names_are_rejected_without_source_reads(self):
		self.request.source_documents = [Row(document_type="Delivery Note", source_document={"name": "DN-1"})]
		with self.assertRaises(ValueError):
			service.resolve_source_documents(self.request)
		self.framework.get_doc.assert_not_called()

	def test_customer_and_depot_sources_cannot_be_mixed(self):
		self.select("DN-1", "SE-1")
		self.request.source_documents[-1].document_type = "Stock Entry"
		with self.assertRaisesRegex(ValueError, "separate requests"):
			service.resolve_source_documents(self.request)

	def test_stock_invoices_remain_supported_but_nonstock_invoices_require_notes(self):
		invoice = Row(name="SI-1", company="Company", customer="Customer", docstatus=1, update_stock=1)
		self.docs[("Sales Invoice", "SI-1")] = invoice
		self.select("SI-1", kind="Sales Invoice")
		self.assertEqual(service.resolve_source_documents(self.request), [invoice])
		invoice.update_stock = 0
		with self.assertRaisesRegex(ValueError, "original Delivery Notes"):
			service.resolve_source_documents(self.request)

	def depot(self):
		self.request.return_context, self.request.source_warehouse = "Depot", "Depot"
		self.docs[("Warehouse", "Depot")] = Row(
			company="Company", disabled=0, is_group=0, warehouse_type="Stores"
		)
		entry = Row(
			name="SE-1",
			company="Company",
			docstatus=1,
			add_to_transit=0,
			items=[Row(name="SED-1", t_warehouse="Depot", transfer_qty=24)],
		)
		self.docs[("Stock Entry", "SE-1")] = entry
		self.select("SE-1", kind="Stock Entry")
		return entry

	def test_depot_sources_must_have_received_into_same_pickup_warehouse(self):
		entry = self.depot()
		self.assertEqual(service.resolve_source_documents(self.request), [entry])
		entry.items[0].t_warehouse = "Another Depot"
		with self.assertRaisesRegex(ValueError, "pickup depot"):
			service.resolve_source_documents(self.request)

	def test_loading_vouchers_and_transit_pickup_warehouses_are_not_manual_receipts(self):
		entry = self.depot()
		entry.add_to_transit = 1
		with self.assertRaises(ValueError):
			service.resolve_source_documents(self.request)
		entry.add_to_transit = 0
		self.docs[("Warehouse", "Depot")].warehouse_type = "Transit"
		with self.assertRaises(ValueError):
			service.resolve_source_documents(self.request)

	def test_phase_one_does_not_enable_multi_document_execution(self):
		self.select("DN-1", "DN-2")
		with self.assertRaisesRegex(ValueError, "not enabled yet"):
			service.guard_phase_one_sources(self.request)
		self.select("DN-1")
		service.guard_phase_one_sources(self.request)

	def test_proof_linked_requests_cannot_pick_additional_sources(self):
		self.request.proof_of_delivery = "POD"
		self.select("DN-1", "DN-2")
		with self.assertRaisesRegex(ValueError, "original source"):
			service.resolve_source_documents(self.request)

	def test_legacy_item_provenance_preserves_uom_quantities_and_status(self):
		before = copy.deepcopy(vars(self.item))
		metadata = service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(
			metadata["items"]["RRI-1"],
			{"source_document_type": "Delivery Note", "source_document": "DN-1", "source_item": "DNI-1"},
		)
		for field, value in before.items():
			self.assertEqual(self.item.get(field), value)
		self.assertEqual(self.request.status, "Awaiting Inspection")
		self.assertEqual(self.request.source_documents[0].posting_date, "2026-10-01")

	def test_same_item_code_and_batch_splits_do_not_merge_distinct_return_rows(self):
		self.request.items.append(
			Row(name="RRI-2", delivery_note_item="DNI-1", batch_no="SECOND", requested_return_qty=1)
		)
		metadata = service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(set(metadata["items"]), {"RRI-1", "RRI-2"})
		self.assertEqual(len(self.request.items), 2)

	def test_unsaved_item_rows_without_names_keep_distinct_provenance(self):
		self.note.items.append(Row(name="DNI-2", item_code="MILK"))
		self.item.name = None
		other = Row(name=None, delivery_note_item="DNI-2")
		self.request.items.append(other)
		service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(self.item.source_item, "DNI-1")
		self.assertEqual(other.source_item, "DNI-2")

	def test_refreshing_metadata_keeps_existing_source_child_identity(self):
		self.request.source_documents = [
			Row(name="SOURCE-CHILD", document_type="Delivery Note", source_document="DN-1")
		]
		service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(self.request.source_documents[0].name, "SOURCE-CHILD")

	def test_client_supplied_mirrors_do_not_become_posting_authorities(self):
		self.request.source_documents = [Row(document_type="Delivery Note", source_document="FORGED")]
		self.request.return_documents = [Row(document_type="Delivery Note", document_name="FORGED")]
		self.item.source_document, self.item.source_item = "FORGED", "FORGED-ITEM"
		service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(self.request.source_documents[0].source_document, "DN-1")
		self.assertFalse(self.request.return_documents)
		self.assertEqual(self.item.source_item, "DNI-1")

	def test_unplanned_depot_source_and_item_are_derived_from_submitted_evidence(self):
		entry = self.depot()
		self.request.delivery_note = None
		self.request.source_documents = []
		self.request.proof_of_delivery = "POD"
		self.docs[("Proof of Delivery", "POD")] = Row(
			collection_reference_doctype="Stock Entry",
			collection_reference_name="SE-1",
			items=[Row(name="PODI", collection_reference_row="SED-1")],
		)
		self.item.delivery_note_item, self.item.source_pod_item = None, "PODI"
		metadata = service.apply_legacy_reference_metadata(self.request)
		self.assertEqual(metadata["items"]["RRI-1"]["source_item"], entry.items[0].name)
		self.assertIsNone(self.request.get("source_stock_entry"))

	def returns(self):
		for name in ("SR-1", "SR-2"):
			self.docs[("Delivery Note", name)] = Row(
				name=name, company="Company", is_return=1, return_against="DN-1"
			)
		self.request.return_stock_document = "SR-1"
		self.backlinks["Delivery Note"] = ["SR-1", "SR-2"]

	def test_all_reverse_linked_returns_are_discovered_without_duplicates(self):
		self.returns()
		metadata = service.build_legacy_reference_metadata(self.request)
		self.assertEqual([row["document_name"] for row in metadata["documents"]], ["SR-1", "SR-2"])
		self.assertTrue(all(row["source_document"] == "DN-1" for row in metadata["documents"]))

	def test_linked_receipts_and_inspection_disposition_entries_are_included(self):
		self.backlinks["Stock Entry Detail"] = ["PICKUP"]
		self.backlinks["Return Inspection"] = ["RIN"]
		self.docs[("Stock Entry", "PICKUP")] = Row(company="Company")
		self.docs[("Return Inspection", "RIN")] = Row(
			name="RIN", company="Company", stock_entry="DISPOSITION"
		)
		self.docs[("Stock Entry", "DISPOSITION")] = Row(company="Company")
		metadata = service.build_legacy_reference_metadata(self.request)
		self.assertEqual(
			{row["document_name"] for row in metadata["documents"]}, {"RIN", "PICKUP", "DISPOSITION"}
		)

	def test_multiple_inspections_sharing_a_disposition_are_deduplicated(self):
		self.backlinks["Return Inspection"] = ["RIN-1", "RIN-2"]
		self.backlinks["Stock Entry"] = ["DISPOSITION"]
		for name in ("RIN-1", "RIN-2"):
			self.docs[("Return Inspection", name)] = Row(name=name, company="Company", stock_entry=None)
		self.movements.return_value = [Row(stock_entry="DISPOSITION")]
		self.docs[("Stock Entry", "DISPOSITION")] = Row(company="Company")
		metadata = service.build_legacy_reference_metadata(self.request)
		self.assertEqual(
			[row["document_name"] for row in metadata["documents"]],
			["DISPOSITION", "RIN-1", "RIN-2"],
		)

	def test_missing_mismatched_or_nonreturn_links_are_not_guessed(self):
		self.request.return_stock_document = "MISSING"
		self.item.delivery_note_item = "MISSING-ITEM"
		metadata = service.build_legacy_reference_metadata(self.request)
		self.assertFalse(metadata["documents"])
		self.assertFalse(metadata["items"])
		self.assertEqual(len(metadata["warnings"]), 2)
		self.request.return_stock_document = "DN-1"
		self.assertFalse(service.build_legacy_reference_metadata(self.request)["documents"])

	def test_cross_company_generated_documents_are_not_mirrored(self):
		self.docs[("Sales Order", "SO")] = Row(company="Other")
		self.request.replacement_sales_order = "SO"
		metadata = service.build_legacy_reference_metadata(self.request)
		self.assertFalse(metadata["documents"])
		self.assertTrue(metadata["warnings"])

	def test_migration_is_idempotent_and_does_not_save_business_documents(self):
		self.returns()
		first = service.persist_legacy_reference_metadata(self.request)
		second = service.persist_legacy_reference_metadata(self.request)
		self.assertEqual(first["changed"], 4)
		self.assertEqual(second["changed"], 0)
		self.assertEqual(
			{row.doctype for row in self.inserted}, {"Return Request Source", "Return Request Document"}
		)
		self.request.save.assert_not_called()
		self.assertEqual(self.request.modified, "2026-10-01 10:00:00.000001")
		self.assertEqual(
			(
				self.item.requested_return_qty,
				self.item.received_qty,
				self.item.uom,
				self.item.conversion_factor,
			),
			(5, 3, "Pcs", 1),
		)
		self.assertTrue(
			all(
				call.kwargs["update_modified"] is False for call in self.framework.db.set_value.call_args_list
			)
		)
		self.assertTrue(
			all(call.args[0] != "Return Request" for call in self.framework.db.set_value.call_args_list)
		)

	def test_conflicting_existing_metadata_is_preserved_for_review(self):
		self.item.source_document = "OTHER"
		result = service.persist_legacy_reference_metadata(self.request)
		self.assertEqual(self.item.source_document, "OTHER")
		self.assertTrue(result["warnings"])

	def test_cancelled_requests_are_backfilled_without_reopening(self):
		self.request.docstatus, self.request.status = 2, "Cancelled"
		service.persist_legacy_reference_metadata(self.request)
		self.assertEqual(self.request.status, "Cancelled")
		self.assertEqual(self.inserted[0].docstatus, 2)


class TestReturnReferenceSchema(unittest.TestCase):
	def definition(self, name):
		root = Path(__file__).resolve().parents[1] / "vuna_transport" / "doctype"
		return json.loads((root / name / f"{name}.json").read_text())

	def test_sources_are_editable_in_drafts_and_outputs_are_read_only(self):
		doc = self.definition("return_request")
		fields = {row["fieldname"]: row for row in doc["fields"]}
		self.assertNotIn("hidden", fields["source_documents"])
		self.assertIn("doc.docstatus != 0", fields["source_documents"]["read_only_depends_on"])
		for name in ("return_documents",):
			self.assertEqual(
				(fields[name].get("hidden", 0), fields[name]["read_only"], fields[name]["no_copy"]), (0, 1, 1)
			)
		for name in (
			"delivery_note",
			"sales_invoice",
			"source_stock_entry",
			"return_stock_document",
			"credit_note",
		):
			self.assertIn(name, fields)

	def test_new_records_are_child_tables_not_standalone_operational_documents(self):
		for name in ("return_request_source", "return_request_document"):
			doc = self.definition(name)
			self.assertEqual(doc["istable"], 1)
			self.assertEqual(doc["permissions"], [])
			self.assertIn(".", doc["creation"])

	def test_item_identity_is_source_aware_without_replacing_original_row_links(self):
		fields = {row["fieldname"]: row for row in self.definition("return_request_item")["fields"]}
		for name in ("source_document_type", "source_document", "source_item"):
			self.assertEqual(fields[name]["read_only"], 1)
			if name != "source_document":
				self.assertEqual(fields[name]["hidden"], 1)
		self.assertEqual(fields["source_document"]["in_list_view"], 1)
		for name in ("delivery_note_item", "sales_invoice_item", "stock_entry_detail"):
			self.assertIn(name, fields)
