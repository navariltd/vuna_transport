"""Draft editing must preserve audit identity and normal stock validation."""

from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.planning import planner_load_edit_service as service


class TestPlannerLoadEditing(TestCase):
	def test_save_requires_post_and_is_not_guest_accessible(self):
		self.assertEqual(
			tuple(frappe.allowed_http_methods_for_whitelisted_func[service.save_draft_plan]), ("POST",)
		)
		self.assertNotIn(service.save_draft_plan, frappe.guest_methods)

	def setUp(self):
		self.load = frappe._dict(
			name="TL",
			company="Company",
			docstatus=0,
			movement_type="Customer Delivery",
			modified="original",
			source_warehouse="Loading Warehouse",
			delivery_orders=[
				frappe._dict(
					name="ROW-OLD",
					transport_demand_item="ITEM-OLD",
					creation="original creation",
					custom_note="Keep this",
				)
			],
		)
		self.load.set = lambda key, value: self.load.update({key: value})
		self.load.append = lambda key, value: self.load[key].append(frappe._dict(value))
		self.load.save = Mock()
		self.load.add_comment = Mock()
		self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.load))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))

		def fail(message, *args, **kwargs):
			raise frappe.ValidationError(message)

		self.enterContext(patch.object(service.frappe, "throw", side_effect=fail))

	def test_requires_write_and_company_access_before_excluding_any_reservation(self):
		service.editable_load("TL", "Company")
		self.permission.assert_called_once_with(self.load, "write")
		self.permission.side_effect = frappe.PermissionError
		with self.assertRaises(frappe.PermissionError):
			service.editable_load("TL")
		self.load.save.assert_not_called()

	def test_submitted_cancelled_or_cross_company_loads_are_never_editable(self):
		for status in (1, 2):
			self.load.docstatus = status
			with self.assertRaises(frappe.ValidationError):
				service.editable_load("TL")
		self.load.docstatus = 0
		with self.assertRaises(frappe.ValidationError):
			service.editable_load("TL", "Other Company")

	def test_preview_excludes_only_the_checked_load_and_keeps_its_loading_warehouse(self):
		candidate = frappe._dict(company="Company", movement_type="Customer Delivery")
		service.apply_edit_context(candidate, "TL")
		self.assertEqual(candidate.name, "TL")
		self.assertEqual(candidate.source_warehouse, "Loading Warehouse")
		candidate.movement_type = "Warehouse Transfer"
		with self.assertRaises(frappe.ValidationError):
			service.apply_edit_context(candidate, "TL")

	def test_stale_editor_cannot_overwrite_another_users_changes(self):
		with self.assertRaisesRegex(frappe.ValidationError, "changed while"):
			service.save_draft_plan("TL", [], "stale")
		self.load.save.assert_not_called()

	def test_save_reconciles_rows_and_uses_document_save_not_direct_database_updates(self):
		candidate = frappe._dict(
			company="Company",
			movement_type="Customer Delivery",
			delivery_orders=[
				frappe._dict(transport_demand="TD", transport_demand_item="ITEM-OLD", allocated_quantity=3),
				frappe._dict(transport_demand="TD", transport_demand_item="ITEM-NEW", allocated_quantity=2),
			],
		)
		with patch(
			"vuna_transport.services.planning.delivery_load_service.build_delivery_load_from_allocations",
			return_value=candidate,
		):
			result = service.save_draft_plan("TL", [], "original", "Van")
		self.assertEqual(result, "TL")
		self.assertEqual(self.load.delivery_orders[0].name, "ROW-OLD")
		self.assertEqual(self.load.delivery_orders[0].allocated_quantity, 3)
		self.assertEqual(self.load.delivery_orders[0].creation, "original creation")
		self.assertEqual(self.load.delivery_orders[0].custom_note, "Keep this")
		self.assertIsNone(self.load.delivery_orders[1].name)
		self.assertEqual(self.load.required_vehicle_category, "Van")
		self.assertEqual(self.load.source_warehouse, "Loading Warehouse")
		self.load.save.assert_called_once_with()
		self.load.add_comment.assert_called_once()
