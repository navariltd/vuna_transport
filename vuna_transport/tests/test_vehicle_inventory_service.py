"""Shared stock must stay owned by one vehicle at every stock-ledger endpoint."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.execution import vehicle_inventory_service as service
from vuna_transport.tests.test_shipment_diversion_documents import Document


class TestVehicleStockEndpoints(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework._dict = frappe._dict
		self.framework.db.get_single_value.return_value = None
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.framework.db.get_value.return_value = "Company"
		self.enterContext(
			patch.object(service, "dimensioned_warehouse", side_effect=lambda name: name == "GIT")
		)
		self.enterContext(
			patch.object(
				service, "mapped_warehouse", side_effect=lambda name: "GIT" if name in ("A", "B") else None
			)
		)
		self.enterContext(patch.object(service, "_require_dimension"))
		self.context = self.enterContext(patch.object(service, "_context_vehicle", return_value="A"))
		self.enterContext(patch.object(service, "_posted_source_vehicle", return_value=None))

	def stock(self, doctype="Stock Entry", **row):
		return Document(
			doctype=doctype, docstatus=0, company="Company", items=[Document(idx=1, item_code="Milk", **row)]
		)

	def test_loading_tags_only_the_vehicle_target(self):
		doc = self.stock(s_warehouse="Production", t_warehouse="GIT")
		service.validate_stock_document(doc)
		self.assertIsNone(doc.items[0].get(service.FIELD))
		self.assertEqual(doc.items[0].get(service.TARGET_FIELD), "A")

	def test_receiving_tags_source_and_clears_mapper_target_tag(self):
		doc = self.stock(s_warehouse="GIT", t_warehouse="Depot", **{service.TARGET_FIELD: "A"})
		service.validate_stock_document(doc)
		self.assertEqual(doc.items[0].get(service.FIELD), "A")
		self.assertIsNone(doc.items[0].get(service.TARGET_FIELD))

	def test_customer_delivery_and_supplier_receipt_use_vehicle_dimension(self):
		for kind in ("Delivery Note", "Purchase Receipt"):
			with self.subTest(kind=kind):
				doc = self.stock(doctype=kind, warehouse="GIT")
				service.validate_stock_document(doc)
				self.assertEqual(doc.items[0].get(service.FIELD), "A")

	def test_return_to_ordinary_warehouse_clears_inherited_delivery_vehicle(self):
		doc = self.stock(doctype="Delivery Note", warehouse="Returns", **{service.FIELD: "A"})
		doc.is_return = 1
		service.validate_stock_document(doc)
		self.assertIsNone(doc.items[0].get(service.FIELD))

	def test_manual_vehicle_handover_retains_distinct_endpoints_in_one_warehouse(self):
		self.context.return_value = None
		doc = self.stock(
			s_warehouse="GIT", t_warehouse="GIT", **{service.FIELD: "A", service.TARGET_FIELD: "B"}
		)
		service.validate_stock_document(doc)
		self.assertEqual(
			(doc.items[0].get(service.FIELD), doc.items[0].get(service.TARGET_FIELD)), ("A", "B")
		)

	def test_missing_vehicle_is_allowed_in_draft_but_never_on_posting(self):
		self.context.return_value = None
		doc = self.stock(s_warehouse="GIT", t_warehouse="Depot")
		service.apply_vehicle_dimensions(doc)
		with self.assertRaisesRegex(ValueError, "Select a Vehicle"):
			service.validate_stock_document(doc)

	def test_linked_cargo_cannot_be_relabelled_as_another_vehicle(self):
		doc = self.stock(s_warehouse="GIT", t_warehouse="Depot", **{service.FIELD: "B"})
		with self.assertRaisesRegex(ValueError, "linked transport vehicle A"):
			service.validate_stock_document(doc)

	def test_vehicle_from_different_company_is_rejected(self):
		self.framework.db.get_value.return_value = "Other Company"
		with self.assertRaisesRegex(ValueError, "document company"):
			service.validate_stock_document(self.stock(s_warehouse="GIT", t_warehouse="Depot"))

	def test_non_stock_invoice_does_not_require_vehicle(self):
		self.context.return_value = None
		doc = self.stock(doctype="Sales Invoice", warehouse="GIT")
		doc.update_stock = 0
		service.validate_stock_document(doc)

	def test_manual_voucher_cannot_bypass_dimension_at_ledger_level(self):
		sle = Document(warehouse="GIT", company="Company", actual_qty=5)
		with self.assertRaisesRegex(ValueError, "Select a Vehicle"):
			service.validate_vehicle_ledger(sle)

	def test_vehicle_batch_shortage_blocks_even_when_warehouse_has_other_stock(self):
		sle = Document(
			warehouse="GIT",
			company="Company",
			item_code="Milk",
			actual_qty=-6,
			posting_date="2026-12-05",
			posting_time="10:00:00",
			serial_no="",
			batch_no="B1",
			serial_and_batch_bundle=None,
			**{service.FIELD: "A"},
		)
		with patch.object(service, "vehicle_stock_balance", return_value=5) as balance:
			with self.assertRaisesRegex(ValueError, "Insufficient stock for Vehicle A"):
				service.validate_vehicle_ledger(sle)
			self.assertEqual(balance.call_args.args[2], "A")
			self.assertEqual(balance.call_args.kwargs["batch"], "B1")

	def test_cancellation_does_not_retag_historical_ledger(self):
		service.validate_vehicle_ledger(Document(warehouse="GIT", is_cancelled=1, actual_qty=-5))


class TestVehicleWarehouseMapping(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.db.get_single_value.return_value = None
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.enterContext(patch.object(service, "_require_dimension"))
		self.framework.db.get_value.return_value = frappe._dict(
			company="Company", warehouse_type="Transit", disabled=0, is_group=0
		)
		self.stock = self.enterContext(patch.object(service, "_has_stock", return_value=False))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail

	def test_multiple_vehicles_can_select_the_same_transit_warehouse(self):
		for name in ("A", "B"):
			service.validate_vehicle_warehouse(
				Document(name=name, company="Company", vuna_transit_warehouse="GIT")
			)

	def test_invalid_warehouse_type_or_company_cannot_be_mapped(self):
		for changes in ({"warehouse_type": "Stores"}, {"company": "Other"}, {"disabled": 1}, {"is_group": 1}):
			self.framework.db.get_value.return_value = frappe._dict(
				company="Company", warehouse_type="Transit", disabled=0, is_group=0, **{}
			)
			self.framework.db.get_value.return_value.update(changes)
			with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "active, non-group"):
				service.validate_vehicle_warehouse(
					Document(name="A", company="Company", vuna_transit_warehouse="GIT")
				)

	def test_mapping_cannot_change_with_vehicle_stock_in_old_warehouse(self):
		self.stock.return_value = True
		doc = Document(
			name="A",
			company="Company",
			vuna_transit_warehouse="NEW",
			previous=Document(vuna_transit_warehouse="GIT"),
		)
		with self.assertRaisesRegex(ValueError, "remaining stock"):
			service.validate_vehicle_warehouse(doc)

	def test_enabling_dimension_does_not_silently_relabel_legacy_stock(self):
		self.stock.return_value = True
		self.framework.get_all.return_value = ["Legacy Vehicle WH"]
		doc = Document(
			name="A",
			company="Company",
			vuna_transit_warehouse="GIT",
			previous=Document(vuna_transit_warehouse=None),
		)
		with self.assertRaisesRegex(ValueError, "Historical stock will not be relabelled"):
			service.validate_vehicle_warehouse(doc)

	def test_shared_mapping_cannot_capture_another_vehicles_occupied_legacy_warehouse(self):
		self.stock.return_value = True
		with patch.object(service, "dimensioned_warehouse", return_value=False):
			with self.assertRaisesRegex(ValueError, "Use an empty Transit Warehouse"):
				service.validate_vehicle_warehouse(
					Document(name="B", company="Company", vuna_transit_warehouse="A's old WH")
				)

	def test_setup_is_idempotent_and_preserves_an_existing_dimension_policy(self):
		self.framework.db.exists.return_value = True
		dimension = MagicMock()
		self.framework.get_doc.return_value = dimension
		with patch("frappe.custom.doctype.custom_field.custom_field.create_custom_fields"):
			service.ensure_vehicle_inventory()
		dimension.add_custom_fields.assert_called_once()
		dimension.save.assert_not_called()
		dimension.insert.assert_not_called()

	def test_historical_shared_warehouse_does_not_revert_to_pooled_stock_after_unmapping(self):
		self.framework.db.exists.side_effect = [False, "HISTORICAL-SLE"]
		self.assertTrue(service.dimensioned_warehouse("GIT"))
		self.assertEqual(self.framework.db.exists.call_args.args[0], "Stock Ledger Entry")


class TestDefaultVehicleWarehouse(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.get_cached_value.return_value = "GIT"
		self.framework.db.get_single_value.return_value = "GIT"
		self.framework.get_all.return_value = []
		self.framework.db.exists.return_value = False
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.enterContext(patch.object(service, "_require_dimension"))
		self.stock = self.enterContext(patch.object(service, "_has_stock", return_value=False))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.vehicle = frappe._dict(company="Company", vuna_transit_warehouse=None)
		self.warehouse = frappe._dict(company="Company", warehouse_type="Transit", disabled=0, is_group=0)
		self.framework.db.get_value.side_effect = (
			lambda kind, name, *args, **kwargs: self.vehicle
			if kind == "Vehicle"
			else self.warehouse.company
			if args and args[0] == "company"
			else self.warehouse
		)

	def test_unassigned_vehicle_inherits_default_without_changing_its_master(self):
		self.assertEqual(service.mapped_warehouse("A"), "GIT")
		self.assertIsNone(self.vehicle.vuna_transit_warehouse)
		self.framework.db.set_value.assert_not_called()

	def test_vehicle_override_takes_priority_over_default(self):
		self.vehicle.vuna_transit_warehouse = "OWN WH"
		self.assertEqual(service.mapped_warehouse("A"), "OWN WH")

	def test_default_does_not_cross_company_boundaries(self):
		self.warehouse.company = "Other Company"
		self.assertIsNone(service.mapped_warehouse("A"))

	def test_existing_legacy_assignment_is_not_silently_redirected(self):
		self.framework.get_all.return_value = ["Legacy WH"]
		self.assertIsNone(service.mapped_warehouse("A"))

	def test_default_is_dimensioned_even_without_vehicle_overrides_or_ledger_history(self):
		self.assertTrue(service.dimensioned_warehouse("GIT"))

	def test_default_must_be_transit_active_and_not_a_group(self):
		for field, bad in (("warehouse_type", "Stores"), ("disabled", 1), ("is_group", 1)):
			with self.subTest(field=field):
				original = self.warehouse.get(field)
				self.warehouse[field] = bad
				with self.assertRaisesRegex(ValueError, "active, non-group Transit"):
					service.validate_default_warehouse(
						Document(
							default_transit_warehouse="NEW",
							previous=Document(default_transit_warehouse="GIT"),
						)
					)
				self.warehouse[field] = original

	def test_enabling_default_does_not_capture_pooled_untagged_stock(self):
		self.stock.return_value = True
		with patch.object(service, "dimensioned_warehouse", return_value=False):
			with self.assertRaisesRegex(ValueError, "existing untagged stock"):
				service.validate_default_warehouse(
					Document(
						default_transit_warehouse="NEW", previous=Document(default_transit_warehouse=None)
					)
				)

	def test_default_cannot_be_cleared_with_vehicle_stock_remaining(self):
		self.framework.get_all.return_value = ["A"]
		query = (
			self.framework.qb.from_.return_value.select.return_value.where.return_value.groupby.return_value
		)
		query.run.return_value = [frappe._dict(qty=5)]
		with patch.object(service, "legacy_warehouses", return_value=[]):
			with self.assertRaisesRegex(ValueError, "remaining stock"):
				service.validate_default_warehouse(
					Document(
						default_transit_warehouse=None, previous=Document(default_transit_warehouse="GIT")
					)
				)

	def test_unchanged_default_does_not_block_unrelated_settings_edits(self):
		self.warehouse.disabled = 1
		service.validate_default_warehouse(
			Document(default_transit_warehouse="GIT", previous=Document(default_transit_warehouse="GIT"))
		)
		self.stock.assert_not_called()

	def test_default_only_vehicle_cannot_override_away_while_stock_remains(self):
		self.stock.return_value = True
		with (
			patch.object(service, "legacy_warehouses", return_value=[]),
			patch.object(service, "dimensioned_warehouse", return_value=True),
		):
			with self.assertRaisesRegex(ValueError, "remaining stock"):
				service.validate_vehicle_warehouse(
					Document(
						name="A",
						company="Company",
						vuna_transit_warehouse="NEW",
						previous=Document(company="Company", vuna_transit_warehouse=None),
					)
				)
