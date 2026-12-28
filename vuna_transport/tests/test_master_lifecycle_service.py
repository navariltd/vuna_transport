"""Masters cannot disappear under open operations; retirement preserves history."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.shared import master_lifecycle_service as service
from vuna_transport.tests.test_shipment_diversion_documents import Document


class Query:
	def __init__(self):
		self.run = MagicMock(return_value=[])

	def __getattr__(self, key):
		return lambda *args, **kwargs: self


class TestMasterLifecycle(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.framework.db.get_single_value.return_value = None
		self.framework.get_all.return_value = []
		# These legacy cases cover upgrades before Company custom fields exist.
		self.framework.get_meta.side_effect = lambda kind: MagicMock(
			has_field=MagicMock(return_value=kind != "Company"),
			get_field=MagicMock(return_value=frappe._dict(label="Default Transit Warehouse")),
		)
		self.framework.get_meta.return_value.get_field.return_value.label = "Default Transit Warehouse"
		self.framework.qb.DocType.side_effect = frappe.qb.DocType
		self.query = Query()
		self.framework.qb.from_.return_value = self.query
		self.wh = Document(
			name="Transit WH", disabled=0, is_group=0, company="Company", warehouse_type="Transit"
		)

	def test_disabling_empty_default_warehouse_is_blocked(self):
		self.framework.db.get_single_value.return_value = self.wh.name
		self.wh.previous = Document(**self.wh.__dict__)
		self.wh.disabled = 1
		with self.assertRaisesRegex(ValueError, "Transport Settings"):
			service.guard_warehouse_change(self.wh)

	def test_deleting_referenced_warehouse_uses_the_same_guard(self):
		self.framework.get_all.side_effect = lambda kind, **kwargs: ["Vehicle A"] if kind == "Vehicle" else []
		with self.assertRaisesRegex(ValueError, "Vehicle A"):
			service.guard_warehouse_removal(self.wh)

	def test_changing_default_to_group_or_non_transit_cannot_bypass_guard(self):
		self.framework.db.get_single_value.return_value = self.wh.name
		for field, value in (("is_group", 1), ("warehouse_type", "Stores"), ("company", "Other")):
			doc = Document(**self.wh.__dict__)
			doc.previous = self.wh
			setattr(doc, field, value)
			with self.subTest(field=field), self.assertRaisesRegex(ValueError, "Transport Settings"):
				service.guard_warehouse_change(doc)

	def test_open_load_demand_return_and_draft_stock_vouchers_are_identified(self):
		for kind, label in (
			("Transport Load", "Transport Load"),
			("Transport Demand", "Transport Demand"),
			("Return Request", "Return Request"),
			("Stock Entry Detail", "Stock Entry"),
			("Delivery Note Item", "Delivery Note"),
			("Purchase Receipt Item", "Purchase Receipt"),
		):
			self.framework.get_all.side_effect = (
				lambda doctype, **kwargs: ["OPEN-1"] if doctype == kind else []
			)
			with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, label + " OPEN-1"):
				service.guard_warehouse_removal(self.wh)

	def test_completed_work_is_excluded_but_open_demands_are_not(self):
		service.guard_warehouse_removal(self.wh)
		calls = {call.args[0]: call.kwargs for call in self.framework.get_all.call_args_list}
		self.assertIn("Delivered", calls["Transport Demand"]["filters"]["status"][1])
		self.assertIn("Resolved", calls["Return Request"]["filters"]["status"][1])
		self.assertEqual(calls["Stock Entry Detail"]["filters"]["docstatus"], 0)

	def test_posted_disposition_does_not_keep_inspection_warehouse_locked(self):
		inspection = Document(name="INSPECT", stock_entry="POSTED")
		self.framework.get_all.side_effect = (
			lambda kind, **kwargs: [inspection] if kind == "Return Inspection" else []
		)
		with patch.object(service, "_inspection_pending", return_value=False) as pending:
			service.guard_warehouse_removal(self.wh)
			pending.assert_called_once_with("INSPECT")
		with patch.object(service, "_inspection_pending", return_value=True):
			with self.assertRaisesRegex(ValueError, "Return Inspection INSPECT"):
				service.guard_warehouse_removal(self.wh)

	def test_unrelated_warehouse_edit_does_not_block_existing_configuration(self):
		self.wh.previous = Document(**self.wh.__dict__)
		self.framework.db.get_single_value.return_value = self.wh.name
		service.guard_warehouse_change(self.wh)
		self.framework.get_all.assert_not_called()

	def test_clearing_legacy_vehicle_is_allowed_with_stock_and_an_active_trip(self):
		self.wh.previous = Document(**self.wh.__dict__, vehicle="Vehicle A")
		self.wh.vehicle = None
		self.framework.get_all.return_value = ["ACTIVE-TRIP"]
		with patch(
			"vuna_transport.services.execution.vehicle_inventory_service._has_stock", return_value=True
		) as has_stock:
			service.guard_warehouse_change(self.wh)
			has_stock.assert_not_called()
		self.framework.get_all.assert_not_called()

	def test_reassigning_legacy_vehicle_still_blocks_stock_and_active_trips(self):
		self.wh.previous = Document(**self.wh.__dict__, vehicle="Vehicle A")
		self.wh.vehicle = "Vehicle B"
		with patch(
			"vuna_transport.services.execution.vehicle_inventory_service._has_stock", return_value=True
		):
			with self.assertRaisesRegex(ValueError, "Vehicle A"):
				service.guard_warehouse_change(self.wh)
		self.framework.get_all.return_value = ["ACTIVE-TRIP"]
		with patch(
			"vuna_transport.services.execution.vehicle_inventory_service._has_stock", return_value=False
		):
			with self.assertRaisesRegex(ValueError, "Delivery Trip ACTIVE-TRIP"):
				service.guard_warehouse_change(self.wh)

	def test_clearing_vehicle_does_not_bypass_warehouse_retirement_guards(self):
		self.wh.previous = Document(**self.wh.__dict__, vehicle="Vehicle A")
		self.wh.vehicle = None
		self.wh.disabled = 1
		self.framework.db.get_single_value.return_value = self.wh.name
		with self.assertRaisesRegex(ValueError, "Transport Settings"):
			service.guard_warehouse_change(self.wh)

	def test_unused_empty_warehouse_is_not_artificially_locked(self):
		service.guard_warehouse_removal(self.wh)
		self.framework.throw.assert_not_called()

	def test_cancel_or_delete_cost_structure_checks_non_submittable_vehicle_links(self):
		self.framework.get_all.side_effect = lambda kind, **kwargs: ["TRUCK"] if kind == "Vehicle" else []
		for method in ("before_cancel", "on_trash"):
			with self.subTest(method=method), self.assertRaisesRegex(ValueError, "Vehicle TRUCK"):
				service.guard_cost_structure_removal(Document(name="Cost"), method)

	def test_cost_structure_assignment_allocation_and_trip_references_are_protected(self):
		for kind in (
			"Transport Cost Structure Assignment",
			"Vehicle Cost Structure Change",
			"Vehicle Allocation",
			"Delivery Trip",
		):
			self.framework.get_all.side_effect = (
				lambda doctype, **kwargs: ["DEPENDENCY"] if doctype == kind else []
			)
			with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, kind + " DEPENDENCY"):
				service.guard_cost_structure_removal(Document(name="Cost"))

	def test_unused_cost_structure_can_be_removed_without_modifying_snapshots(self):
		service.guard_cost_structure_removal(Document(name="Cost"))
		self.framework.db.set_value.assert_not_called()
		self.framework.db.delete.assert_not_called()

	def test_new_estimates_reject_disabled_cancelled_draft_and_missing_structures(self):
		from vuna_transport.services.costing import transport_cost_estimation_service as costing

		for structure in (
			None,
			frappe._dict(docstatus=0, disabled=0),
			frappe._dict(docstatus=2, disabled=0),
			frappe._dict(docstatus=1, disabled=1),
		):
			self.framework.db.get_value.return_value = structure
			for calculate in (
				lambda: costing.get_applicable_cost_structure_assignment(
					Document(vuna_transport_cost_structure="Cost"), "Company"
				),
				lambda: costing.get_applicable_cost_structure_assignment_for_load(
					Document(company="Company"), "Cost"
				),
			):
				with (
					self.subTest(structure=structure),
					self.assertRaisesRegex(ValueError, "saved cost snapshots are unchanged"),
				):
					calculate()
		self.framework.db.set_value.assert_not_called()

	def test_company_specific_structure_cannot_price_another_company(self):
		self.framework.db.get_value.return_value = frappe._dict(docstatus=1, disabled=0, company="Other")
		with self.assertRaisesRegex(ValueError, "does not belong"):
			service.require_active_cost_structure("Cost", "Company")

	def test_submitted_shared_structure_is_usable(self):
		self.framework.db.get_value.return_value = frappe._dict(docstatus=1, disabled=0, company=None)
		service.require_active_cost_structure("Cost", "Company")

	def test_retired_unchanged_vehicle_reference_allows_unrelated_master_edits(self):
		from vuna_transport.services.fleet import fleet_service

		self.framework.db.get_value.return_value = frappe._dict(
			docstatus=1, disabled=1, company="Company", vehicle_owner="Company"
		)
		values = dict(vuna_transport_cost_structure="Cost", company="Company", vuna_vehicle_owner="Company")
		vehicle = Document(**values, previous=Document(**values))
		with patch.object(fleet_service, "frappe", self.framework):
			fleet_service._validate_vehicle_cost_structure(vehicle)
			vehicle.previous = None
			with self.assertRaisesRegex(ValueError, "cannot be assigned"):
				fleet_service._validate_vehicle_cost_structure(vehicle)
