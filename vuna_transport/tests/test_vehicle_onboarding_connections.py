from unittest import TestCase

import frappe
from frappe.desk.notifications import get_internal_links

from vuna_transport.vuna_transport.doctype.vehicle_onboarding.vehicle_onboarding_dashboard import (
	get_data,
)


class TestVehicleOnboardingConnections(TestCase):
	def test_connection_resolves_only_the_created_vehicle_and_is_empty_before_approval(self):
		data = get_data()
		self.assertIn("Vehicle", [item for group in data["transactions"] for item in group["items"]])
		for vehicle, expected in ((None, []), ("KDA 123A", ["KDA 123A"])):
			with self.subTest(vehicle=vehicle):
				connection = get_internal_links(
					frappe._dict(vehicle=vehicle), data["internal_links"]["Vehicle"], "Vehicle"
				)
				self.assertEqual(connection["names"], expected)
				self.assertEqual(connection["count"], len(expected))
