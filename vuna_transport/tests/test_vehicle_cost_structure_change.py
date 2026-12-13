"""First selection is editable; later changes must preserve their audit chain."""

from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.fleet import vehicle_cost_structure_service as service


class Doc(frappe._dict):
	def is_new(self):
		return bool(self.get("_new"))


class TestVehicleCostStructureChange(TestCase):
	def setUp(self):
		self.vehicle = Doc(
			name="VEH",
			company="Company",
			vuna_vehicle_owner="Company",
			vuna_transport_cost_structure="Old",
			add_comment=Mock(),
		)
		self.change = Doc(
			name="CHANGE",
			vehicle="VEH",
			company="Forged",
			previous_cost_structure="Old",
			new_cost_structure="New",
			reason="New contract",
			docstatus=0,
		)
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.get_doc = self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.vehicle))
		self.get_value = self.enterContext(patch.object(service.frappe.db, "get_value", return_value=None))
		self.structure_validation = self.enterContext(
			patch("vuna_transport.services.fleet.fleet_service._validate_vehicle_cost_structure")
		)

	def test_first_selection_is_allowed_but_saved_structures_cannot_be_replaced_or_cleared(self):
		for current, target, allowed in [
			(None, "New", True),
			("Old", "Old", True),
			("Old", "New", False),
			("Old", None, False),
		]:
			self.get_value.return_value = current
			vehicle = Doc(name="VEH", vuna_transport_cost_structure=target)
			with self.subTest(current=current, target=target):
				if allowed:
					service.guard_vehicle_change(vehicle)
				else:
					with self.assertRaisesRegex(frappe.ValidationError, "Change Cost Structure"):
						service.guard_vehicle_change(vehicle)
		self.get_value.assert_called_with("Vehicle", "VEH", "vuna_transport_cost_structure", for_update=True)

	def test_new_vehicle_can_receive_initial_structure(self):
		service.guard_vehicle_change(Doc(_new=True, vuna_transport_cost_structure="New"))
		self.get_value.assert_not_called()

	def test_new_change_derives_previous_structure_company_and_chain_instead_of_trusting_client(self):
		self.change._new = True
		self.change.previous_cost_structure = "Forged"
		self.change.effective_on = "2099-01-01"
		self.change.applied_by = "someone@example.com"
		self.get_value.return_value = Doc(name="PREVIOUS", effective_on="2026-12-01")
		service.validate_change(self.change)
		self.assertEqual(self.change.previous_cost_structure, "Old")
		self.assertEqual(self.change.company, "Company")
		self.assertEqual(self.change.previous_change, "PREVIOUS")
		self.assertIsNone(self.change.effective_on)
		self.assertIsNone(self.change.applied_by)
		self.permission.assert_any_call(self.vehicle, "write")
		self.get_doc.assert_any_call("Vehicle", "VEH", for_update=True)
		self.structure_validation.assert_called_once()

	def test_rejects_missing_baseline_same_structure_and_stale_drafts(self):
		for field, value, message in [
			("vuna_transport_cost_structure", None, "initial Cost Structure"),
			("vuna_transport_cost_structure", "New", "changed after"),
		]:
			with self.subTest(value=value), patch.dict(self.vehicle, {field: value}):
				with self.assertRaisesRegex(frappe.ValidationError, message):
					service.validate_change(self.change)
		self.change.new_cost_structure = "Old"
		with self.assertRaisesRegex(frappe.ValidationError, "must differ"):
			service.validate_change(self.change)

	def test_a_round_trip_to_the_same_structure_still_invalidates_an_old_draft(self):
		self.get_value.return_value = Doc(name="INTERVENING", effective_on="2026-12-13")
		with self.assertRaisesRegex(frappe.ValidationError, "changed after"):
			service.validate_change(self.change)

	def test_permission_failure_prevents_applying_a_change(self):
		self.permission.side_effect = frappe.PermissionError
		with patch.object(service.frappe.db, "set_value") as write:
			with self.assertRaises(frappe.PermissionError):
				service.prepare_change(self.change)
			write.assert_not_called()

	def test_submission_records_server_time_and_actor_and_only_updates_vehicle(self):
		self.change.docstatus = 1
		with patch.object(service, "now_datetime", return_value="2026-12-13 09:00:00"):
			service.prepare_change(self.change)
		self.assertEqual(self.change.effective_on, "2026-12-13 09:00:00")
		self.assertEqual(self.change.applied_by, frappe.session.user)
		with (
			patch.object(service.frappe.db, "set_value") as write,
			patch.object(service.frappe, "clear_document_cache") as cache,
		):
			service.apply_change(self.change)
			write.assert_called_once_with("Vehicle", "VEH", "vuna_transport_cost_structure", "New")
			cache.assert_called_once_with("Vehicle", "VEH")
		self.vehicle.add_comment.assert_called_once()

	def test_applied_changes_cannot_be_cancelled_even_via_direct_server_call(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Record a new change"):
			service.reject_reversal(self.change)
