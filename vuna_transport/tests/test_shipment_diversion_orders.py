"""Existing orders retain commercial terms, row identity and uncommitted stock limits."""

import inspect
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils.typing_validations import transform_parameter_types

from vuna_transport.services.execution import shipment_diversion_documents as documents
from vuna_transport.services.execution import shipment_diversion_order_service as service
from vuna_transport.tests.test_shipment_diversion_documents import Document


class TestExistingDiversionOrder(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.throw.side_effect = lambda message, *a, **kw: self.fail_rule(message)
		self.framework.get_cached_value.return_value = 0
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.real_capacity = service.order_capacity
		self.enterContext(patch.object(service, "get_allowance_for", return_value=(0, {}, None, None)))
		self.capacity = self.enterContext(patch.object(service, "order_capacity", return_value={"SOI": 48}))
		self.original = frappe._dict(
			name="SOI",
			idx=1,
			item_code="Milk",
			stock_uom="Pcs",
			uom="Pcs",
			conversion_factor=1,
			qty=100,
			delivered_qty=10,
			rate=25,
		)
		self.order = Document(
			doctype="Sales Order",
			name="SO",
			docstatus=1,
			status="To Deliver",
			customer="B",
			company="Company",
			shipping_address_name="Address B",
			items=[self.original],
		)
		self.planned = frappe._dict(
			name="SDI",
			item_code="Milk",
			stock_uom="Pcs",
			uom="Carton",
			qty=2,
			stock_qty=48,
			conversion_factor=24,
			batch_no="B1",
			serial_no="",
			sales_order_item="SOI",
		)
		self.diversion = Document(
			name="SD",
			company="Company",
			customer="B",
			delivery_address="Address B",
			destination_type="Customer",
			vehicle_warehouse="Vehicle",
			docstatus=1,
			items=[self.planned],
			db_set=MagicMock(),
		)
		self.framework.get_doc.return_value = self.order

	@staticmethod
	def fail_rule(message):
		raise ValueError(message)

	def test_different_uom_matches_by_physical_stock_and_requires_read_permission(self):
		rows = service.validate_mapping(self.diversion, self.order)
		self.assertIs(rows["SOI"], self.original)
		self.permission.assert_called_with(self.order, "read")

	def test_invalid_customer_company_status_address_and_order_ownership_are_rejected(self):
		for field, value in (
			("customer", "Other"),
			("company", "Other"),
			("docstatus", 0),
			("status", "Closed"),
			("status", "On Hold"),
			("shipping_address_name", "Other"),
			("vuna_shipment_diversion", "OTHER-SD"),
		):
			with self.subTest(field=field, value=value):
				previous = self.order.get(field)
				setattr(self.order, field, value)
				with self.assertRaises(ValueError):
					service.validate_mapping(self.diversion, self.order)
				setattr(self.order, field, previous)

	def test_multiple_lots_cannot_each_claim_the_full_same_order_row_balance(self):
		self.diversion.items.append(frappe._dict(self.planned, name="SDI-2", batch_no="B2"))
		with self.assertRaisesRegex(ValueError, "insufficient uncommitted"):
			service.validate_mapping(self.diversion, self.order)
		self.capacity.return_value = {"SOI": 96}
		service.validate_mapping(self.diversion, self.order)

	def test_forged_missing_extra_or_incompatible_order_rows_are_rejected(self):
		for mapping in ({}, {"SDI": "FOREIGN"}, {"SDI": "SOI", "EXTRA": "SOI"}):
			with self.assertRaises(ValueError):
				service.validate_mapping(self.diversion, self.order, mapping)
		for field, value in (
			("item_code", "Other"),
			("stock_uom", "Kg"),
			("conversion_factor", 0),
			("conversion_factor", float("nan")),
			("delivered_by_supplier", 1),
		):
			with self.subTest(field=field):
				previous = self.original.get(field)
				self.original[field] = value
				with self.assertRaises(ValueError):
					service.validate_mapping(self.diversion, self.order)
				self.original[field] = previous

	def test_order_uom_whole_number_rule_is_checked_before_reserving(self):
		self.original.conversion_factor = 25
		self.original.uom = "Carton"
		self.framework.get_cached_value.return_value = 1
		with self.assertRaisesRegex(ValueError, "whole units"):
			service.validate_mapping(self.diversion, self.order)

	def test_selection_locks_order_and_writes_only_diversion_links(self):
		with patch.object(service, "_editable_diversion", return_value=self.diversion):
			result = service.use_existing_sales_order("SD", "SO", {"SDI": "SOI"})
		self.framework.get_doc.assert_called_with("Sales Order", "SO", for_update=True)
		self.assertEqual(result, {"doctype": "Sales Order", "name": "SO"})
		self.framework.db.set_value.assert_called_once_with(
			"Shipment Diversion Item", "SDI", "sales_order_item", "SOI", update_modified=False
		)
		self.diversion.db_set.assert_called_once_with(
			{"sales_order": "SO", "use_existing_sales_order": 1}, update_modified=True
		)
		self.assertIsNone(self.order.get("vuna_shipment_diversion"))
		self.assertEqual(self.original.rate, 25)

	def test_invalid_client_mapping_does_not_write_a_reservation(self):
		with patch.object(service, "_editable_diversion", return_value=self.diversion):
			# A JSON string passes the transport-level type check, but its decoded
			# list must still be rejected by the business validation.
			for mapping in ("[]", {"SDI": 123}, {"SDI": "FOREIGN"}):
				with self.assertRaises(ValueError):
					service.use_existing_sales_order("SD", "SO", mapping)
		self.framework.db.set_value.assert_not_called()
		self.diversion.db_set.assert_not_called()

	def test_raw_list_mapping_is_rejected_by_the_api_type_boundary(self):
		with self.assertRaises(frappe.FrappeTypeError):
			transform_parameter_types(
				inspect.unwrap(service.use_existing_sales_order),
				(),
				{
					"shipment_diversion": "SD",
					"sales_order": "SO",
					"item_rows": [],
				},
			)
		self.framework.db.set_value.assert_not_called()
		self.diversion.db_set.assert_not_called()

	def test_order_change_requires_removing_onward_execution_first(self):
		with (
			patch.object(documents, "document_context", return_value=self.diversion),
			patch.object(documents, "existing_document", return_value=Document(name="DN")),
		):
			with self.assertRaisesRegex(ValueError, "onward Delivery Note"):
				service._editable_diversion("SD")

	def test_removal_releases_mapping_without_cancelling_or_deleting_order(self):
		self.diversion.sales_order, self.diversion.use_existing_sales_order = "SO", 1
		with patch.object(service, "_editable_diversion", return_value=self.diversion):
			service.remove_existing_sales_order("SD")
		self.framework.db.set_value.assert_called_once_with(
			"Shipment Diversion Item", "SDI", "sales_order_item", None, update_modified=False
		)
		self.diversion.db_set.assert_called_once_with(
			{"sales_order": None, "use_existing_sales_order": 0}, update_modified=True
		)
		self.framework.delete_doc.assert_not_called()

	def test_note_creation_keeps_order_rates_and_omits_unrelated_items(self):
		from erpnext.selling.doctype.sales_order import sales_order
		from frappe.contacts.doctype.address import address

		self.diversion.use_existing_sales_order = 1
		self.diversion.items.append(
			frappe._dict(self.planned, name="SDI-2", stock_qty=24, qty=1, batch_no="B2")
		)
		template = Document(
			name="TEMP",
			item_code="Milk",
			so_detail="SOI",
			against_sales_order="SO",
			uom="Pcs",
			conversion_factor=1,
			rate=25,
			qty=90,
		)
		note = Document(
			items=[template, Document(so_detail="UNRELATED")], calculate_taxes_and_totals=MagicMock()
		)
		with (
			patch.object(documents, "frappe", self.framework),
			patch.object(service, "validate_mapping"),
			patch.object(sales_order, "make_delivery_note", return_value=note),
			patch.object(address, "get_address_display", return_value="Destination"),
			patch.object(documents, "_bundle") as bundle,
		):
			documents._make_existing_order_delivery(self.diversion, self.order)
		self.assertEqual(len(note.items), 2)
		self.assertEqual([row.qty for row in note.items], [48, 24])
		self.assertEqual([row.vuna_diversion_item for row in note.items], ["SDI", "SDI-2"])
		self.assertTrue(
			all(
				row.so_detail == "SOI" and row.rate == 25 and row.warehouse == "Vehicle" for row in note.items
			)
		)
		self.assertEqual(template.qty, 90)
		self.assertEqual(note.shipping_address_name, "Address B")
		self.assertEqual(bundle.call_count, 2)

	def test_existing_order_delivery_validation_uses_stock_not_original_sales_uom(self):
		self.diversion.use_existing_sales_order = 1
		note = Document(
			doctype="Delivery Note",
			is_return=0,
			items=[
				frappe._dict(self.planned, vuna_diversion_item="SDI", qty=48, uom="Pcs", conversion_factor=1)
			],
		)
		with patch.object(documents, "_check_identity"):
			documents.validate_rows(note, self.diversion)
			note.items[0].qty = 49
			with patch.object(documents, "frappe", self.framework), self.assertRaises(ValueError):
				documents.validate_rows(note, self.diversion)

	def test_existing_order_is_not_an_owned_document_blocking_diversion_cancellation(self):
		self.diversion.use_existing_sales_order = 1
		with (
			patch.object(
				documents,
				"existing_document",
				side_effect=lambda doc, kind: self.order if kind == "Sales Order" else None,
			),
			patch("vuna_transport.services.execution.shipment_diversion_exceptions.require_no_followups"),
			patch("vuna_transport.services.execution.shipment_diversion_execution.guard_execution_removal"),
		):
			documents.guard_diversion_cancellation(self.diversion)

	def test_ordinary_order_cannot_be_cancelled_while_reserved(self):
		self.framework.db.exists.return_value = "SD"
		with self.assertRaisesRegex(ValueError, "active Shipment Diversion"):
			service.guard_existing_order_removal(self.order)

	def test_other_delivery_can_use_remainder_but_not_the_reservation(self):
		self.enterContext(patch.object(service, "pending_diversion_stock", return_value={"SOI": 48}))
		note = Document(
			name="DN",
			docstatus=0,
			items=[frappe._dict(against_sales_order="SO", so_detail="SOI", stock_qty=48)],
		)
		service.validate_unreserved_delivery(note)
		note.items[0].stock_qty = 49
		with self.assertRaisesRegex(ValueError, "reserved for a Shipment Diversion"):
			service.validate_unreserved_delivery(note)

	def test_stock_invoice_respects_reservations_but_financial_only_invoice_does_not(self):
		self.enterContext(patch.object(service, "pending_diversion_stock", return_value={"SOI": 48}))
		invoice = Document(
			doctype="Sales Invoice",
			name="SI",
			docstatus=0,
			update_stock=0,
			items=[frappe._dict(sales_order="SO", so_detail="SOI", stock_qty=49)],
		)
		service.validate_unreserved_delivery(invoice)
		self.framework.get_doc.assert_not_called()
		invoice.update_stock = 1
		with self.assertRaisesRegex(ValueError, "reserved for a Shipment Diversion"):
			service.validate_unreserved_delivery(invoice)

	def test_transport_planning_deducts_diversion_reservations_in_stock_units(self):
		from vuna_transport.services.demand import delivery_order_service as sales
		from vuna_transport.services.demand.sales_transport_demand_service import sales_source_key
		from vuna_transport.services.planning import customer_demand_load_service as planning
		from vuna_transport.services.planning import transport_load_service as loads

		self.original.uom, self.original.conversion_factor = "Carton", 24
		self.original.qty, self.original.delivered_qty = 10, 2
		item = frappe._dict(
			name="DI",
			source_item="SOI",
			sales_order_item="SOI",
			item_code="Milk",
			transaction_uom="Carton",
			stock_uom="Pcs",
			conversion_factor=24,
			stock_qty=240,
		)
		demand = Document(
			company="Company",
			source_document="SO",
			source_key=sales_source_key("SO", ("GROUP",), ["SOI"]),
			items=[item],
		)
		with (
			patch.object(planning, "frappe", self.framework),
			patch.object(service, "pending_diversion_stock", return_value={"SOI": 48}),
			patch.object(loads, "get_committed_quantities", return_value={}),
			patch.object(planning, "posted_sales_quantities", return_value={}),
			patch.object(sales, "_get_group_key", return_value=("GROUP",)),
		):
			self.order.check_permission = MagicMock()
			result = planning.available_items(demand)
		self.assertEqual(result["DI"]["available_stock_qty"], 144)
		self.assertEqual(result["DI"]["available_quantity"], 6)

	def test_capacity_subtracts_loads_drafts_and_diversions_without_changing_order(self):
		query = MagicMock()
		for method in ("join", "on", "select", "where", "groupby"):
			getattr(query, method).return_value = query
		query.run.side_effect = [[("SOI", 5)], [("SOI", 3)]]
		self.framework.qb.from_.return_value = query
		with (
			patch.object(service, "pending_diversion_stock", return_value={"SOI": 20}),
			patch.object(service, "pending_load_stock", return_value={"SOI": 30}),
		):
			self.assertEqual(self.real_capacity(self.order), {"SOI": 32})

	def test_allowance_uses_erpnext_item_override_and_global_fallback_with_uom_conversion(self):
		from erpnext.controllers import status_updater

		self.original.qty, self.original.conversion_factor = 10, 24
		self.order.items += [
			frappe._dict(self.original, name="SOI-2", item_code="Other"),
			frappe._dict(self.original, name="SOI-3", item_code="Third"),
		]
		with (
			patch.object(service, "get_allowance_for", status_updater.get_allowance_for),
			patch.object(status_updater, "frappe") as framework,
		):
			framework._dict = frappe._dict
			framework.get_cached_value.side_effect = [(20, 0), (0, 0), (None, 0)]
			framework.get_single_value.return_value = 10
			self.assertEqual(service.order_stock_limits(self.order), {"SOI": 288, "SOI-2": 264, "SOI-3": 264})
			framework.get_single_value.assert_called_once_with(
				"Stock Settings", "over_delivery_receipt_allowance"
			)

	def test_allowance_is_on_original_order_qty_not_remaining_qty_and_keeps_reservations(self):
		query = MagicMock()
		for method in ("join", "on", "select", "where", "groupby"):
			getattr(query, method).return_value = query
		query.run.return_value = []
		self.framework.qb.from_.return_value = query
		self.original.qty, self.original.delivered_qty, self.original.conversion_factor = 10, 8, 24
		with (
			patch.object(service, "get_allowance_for", return_value=(20, {}, None, None)),
			patch.object(service, "pending_diversion_stock", return_value={"SOI": 24}),
			patch.object(service, "pending_load_stock", return_value={"SOI": 24}),
		):
			# 12 cartons allowed - 8 delivered - 1 reserved - 1 loaded = 2 cartons.
			self.assertAlmostEqual(self.real_capacity(self.order)["SOI"], 48)

	def test_fully_delivered_order_can_use_only_its_remaining_allowance(self):
		query = MagicMock()
		for method in ("join", "on", "select", "where", "groupby"):
			getattr(query, method).return_value = query
		query.run.return_value = []
		self.framework.qb.from_.return_value = query
		self.order.status = "Completed"
		self.original.qty, self.original.delivered_qty = 100, 100
		self.planned.stock_qty, self.planned.qty = 10, 10 / 24
		with (
			patch.object(service, "get_allowance_for", return_value=(10, {}, None, None)),
			patch.object(service, "pending_diversion_stock", return_value={}),
			patch.object(service, "pending_load_stock", return_value={}),
		):
			self.capacity.side_effect = self.real_capacity
			service.validate_mapping(self.diversion, self.order)
			self.planned.stock_qty = 11
			with self.assertRaisesRegex(ValueError, "insufficient uncommitted"):
				service.validate_mapping(self.diversion, self.order)
			self.original.delivered_qty = 110
			self.assertEqual(self.real_capacity(self.order)["SOI"], 0)

	def test_zero_allowance_keeps_the_original_order_quantity_limit(self):
		self.assertEqual(service.order_stock_limits(self.order)["SOI"], 100)

	def test_fully_delivered_row_omitted_by_standard_mapper_is_mapped_with_its_own_prices(self):
		from erpnext.selling.doctype.sales_order import sales_order
		from frappe.contacts.doctype.address import address
		from frappe.model import mapper

		note = Document(items=[], run_method=MagicMock(), calculate_taxes_and_totals=MagicMock())

		def map_row(source, target, table_map, parent):
			self.assertEqual(table_map["field_map"]["name"], "so_detail")
			return target.append(
				"items", dict(source, so_detail=source.name, against_sales_order=parent.name)
			)

		with (
			patch.object(documents, "frappe", self.framework),
			patch.object(service, "validate_mapping", return_value={"SOI": self.original}),
			patch.object(sales_order, "make_delivery_note", return_value=note) as make_note,
			patch.object(address, "get_address_display", return_value="Destination"),
			patch.object(mapper, "map_child_doc", side_effect=map_row),
			patch.object(documents, "_bundle"),
		):
			documents._make_existing_order_delivery(self.diversion, self.order)
		make_note.assert_called_once_with("SO", kwargs={"filtered_children": ["SOI"]})
		self.assertEqual(note.items[0].rate, 25)
		self.assertEqual(note.items[0].qty, 48)
		self.assertEqual(note.items[0].so_detail, "SOI")
		self.assertEqual(note.items[0].vuna_diversion_item, "SDI")
		note.run_method.assert_called_once_with("set_missing_values")

	def test_posted_diversion_quantities_are_not_reserved_twice(self):
		query = MagicMock()
		for method in ("join", "on", "select", "where", "groupby"):
			getattr(query, method).return_value = query
		query.run.side_effect = [
			[frappe._dict(name="SDI", sales_order_item="SOI", stock_qty=48)],
			[("SDI", 24)],
		]
		self.framework.qb.from_.return_value = query
		self.assertEqual(service.pending_diversion_stock(["SOI"]), {"SOI": 24})
