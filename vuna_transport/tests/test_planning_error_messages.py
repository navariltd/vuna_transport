"""Planning messages expose business context without rendering document values as markup."""

import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.planning.planning_error_messages import conflict_message


class TestPlanningErrorMessages(unittest.TestCase):
	def test_context_and_action_are_included_and_dynamic_html_is_escaped(self):
		docs = [
			frappe._dict(
				name="TD-<img src=x>", customer="A & B", source_document="SO-1", transport_zone="Eastern"
			),
			frappe._dict(name="TD-2", source_document="SO-2", transport_zone=None),
		]
		message = conflict_message("transport zones", docs, "transport_zone")
		for value in (
			"SO-1",
			"SO-2",
			"Eastern",
			"Not set",
			"Bundle these demands separately",
			"&lt;img",
			"A &amp; B",
		):
			self.assertIn(value, message)
		self.assertNotIn("<img", message)

	def test_capacity_validation_reports_all_reasons_not_only_the_first(self):
		from vuna_transport.services.planning import delivery_load_service as capacity

		with (
			patch.object(capacity, "configure_category_capacities"),
			patch.object(capacity, "get_capacity_buffer_percentage", return_value=0),
			patch.object(capacity, "_capacity_override_enabled", return_value=False),
			patch.object(
				capacity,
				"evaluate_vehicle_category",
				return_value={
					"compatible": False,
					"rejections": ["Weight: 20 required, 10 available", "Refrigeration is required"],
				},
			),
			self.assertRaises(frappe.ValidationError) as caught,
		):
			capacity.validate_capacity(frappe._dict(), frappe._dict(name="Truck", disabled=0))
		message = str(caught.exception)
		self.assertIn("Weight: 20", message)
		self.assertIn("Refrigeration", message)
		self.assertIn("Reduce or split", message)
