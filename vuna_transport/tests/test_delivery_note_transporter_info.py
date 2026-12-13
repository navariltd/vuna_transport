"""Allocation-created Delivery Notes use the allocated transport resources."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.integrations import erpnext_integration as service


class TestDeliveryNoteTransporterInfo(TestCase):
	def setUp(self):
		self.note = frappe._dict(lr_no="Existing receipt", lr_date="2026-12-13")
		self.allocation = frappe._dict(
			docstatus=1,
			allocation_type="Subcontractor",
			vehicle="VEHICLE",
			driver="DRIVER",
			supplier="SUPPLIER",
		)

	def test_subcontractor_resources_and_display_names_are_fetched_from_the_allocation(self):
		values = {
			("Vehicle", "VEHICLE", "license_plate"): "KCA 620U",
			("Driver", "DRIVER", "full_name"): "Driver Name",
			("Supplier", "SUPPLIER", "supplier_name"): "Transport Company",
		}
		with patch.object(service.frappe.db, "get_value", side_effect=lambda *args: values[args]):
			service._set_delivery_note_transporter_info(self.note, self.allocation)
		self.assertEqual(self.note.vehicle_no, "KCA 620U")
		self.assertEqual(self.note.driver, "DRIVER")
		self.assertEqual(self.note.driver_name, "Driver Name")
		self.assertEqual(self.note.transporter, "SUPPLIER")
		self.assertEqual(self.note.transporter_name, "Transport Company")
		self.assertEqual(self.note.lr_no, "Existing receipt")
		self.assertEqual(self.note.lr_date, "2026-12-13")

	def test_owned_fleet_clears_stale_external_transporter_details(self):
		self.allocation.allocation_type = "Owned Fleet"
		self.note.update(transporter="Other supplier", transporter_name="Other name")
		with patch.object(service.frappe.db, "get_value", return_value=None) as read:
			service._set_delivery_note_transporter_info(self.note, self.allocation)
		self.assertIsNone(self.note.transporter)
		self.assertIsNone(self.note.transporter_name)
		self.assertEqual(self.note.vehicle_no, "VEHICLE")
		self.assertFalse(any(call.args[0] == "Supplier" for call in read.call_args_list))

	def test_creation_without_a_submitted_allocation_keeps_existing_transport_details(self):
		self.note.update(vehicle_no="Existing vehicle", driver="Existing driver")
		for allocation in (None, frappe._dict(docstatus=0), frappe._dict(docstatus=2)):
			with self.subTest(allocation=allocation), patch.object(service.frappe.db, "get_value") as read:
				service._set_delivery_note_transporter_info(self.note, allocation)
				read.assert_not_called()
				self.assertEqual(self.note.vehicle_no, "Existing vehicle")
				self.assertEqual(self.note.driver, "Existing driver")
