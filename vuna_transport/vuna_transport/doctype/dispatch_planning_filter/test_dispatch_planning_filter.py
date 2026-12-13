# Copyright (c) 2026, Vuna Transport contributors and contributors
# For license information, please see license.txt

import frappe
from frappe.tests import UnitTestCase

from vuna_transport.services.planning.dispatch_filter_service import eligible_filter_fields


class TestDispatchPlanningFilter(UnitTestCase):
	def test_available_filter_fields_come_from_readable_metadata(self):
		fields = eligible_filter_fields("Transport Demand")
		self.assertEqual(fields["delivery_group"]["options"], "Delivery Group")
		self.assertNotIn("company", fields)
		self.assertNotIn("__raw_sql__", fields)

	def test_duplicate_active_filter_is_rejected(self):
		first = frappe.get_doc(
			{
				"doctype": "Dispatch Planning Filter",
				"filter_name": "Test Delivery Group",
				"field_key": "transport_handling_profile",
				"filter_label": "Transport Handling Profile",
			}
		)
		first.insert(ignore_permissions=True)
		self.addCleanup(lambda: frappe.delete_doc("Dispatch Planning Filter", first.name, force=True))
		second = frappe.get_doc(
			{
				"doctype": "Dispatch Planning Filter",
				"filter_name": "Test Delivery Group 2",
				"field_key": "transport_handling_profile",
				"filter_label": "Transport Handling Profile",
			}
		)
		with self.assertRaises(frappe.ValidationError):
			second.insert(ignore_permissions=True)
