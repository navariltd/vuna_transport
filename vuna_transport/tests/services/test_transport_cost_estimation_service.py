# Copyright (c) 2026, Yovuna Technologies Limited and contributors
# For license information, please see license.txt

from types import SimpleNamespace
from unittest.mock import patch

from frappe.tests import UnitTestCase

from vuna_transport.services.costing.transport_cost_estimation_service import (
	CostContext,
	_destination_rate,
	estimate_cost_component,
	estimate_transport_cost_for_loads,
)


class TestTransportCostEstimationService(UnitTestCase):
	def setUp(self):
		# Component/profile tests supply their own structure fixtures; lifecycle
		# eligibility is exercised separately against real and mocked masters.
		self.enterContext(
			patch(
				"vuna_transport.services.costing.transport_cost_estimation_service.require_active_cost_structure"
			)
		)
		self.vehicle = SimpleNamespace(
			name="KDA 123A",
			vuna_expected_fuel_efficiency=5,
			uom="Kilometer",
		)
		self.context = CostContext(
			company="Yovuna Tech",
			load=SimpleNamespace(name="DL-001"),
			vehicle=self.vehicle,
			date="2026-09-09",
			distance=300,
			distance_uom="Kilometer",
			distance_source="Planned Distance",
			destination="Nairobi",
			destinations=["Nairobi"],
		)

	def test_per_distance_component(self):
		component = SimpleNamespace(
			cost_component="Distance Charge",
			calculation_basis="Per Distance",
			cost_nature="Variable",
			rate=75,
			rate_uom="Kilometer",
		)

		result = estimate_cost_component(component, self.context)

		self.assertEqual(result["quantity"], 300)
		self.assertEqual(result["amount"], 22500)
		self.assertEqual(result["uom"], "Kilometer")

	@patch("vuna_transport.services.costing.transport_cost_estimation_service.estimate_transport_cost")
	@patch("vuna_transport.services.costing.transport_cost_estimation_service._resolve_document")
	def test_combined_load_estimate_sums_loads_and_fixed_cost_once(
		self, resolve_document, estimate_transport_cost
	):
		load_one = SimpleNamespace(name="DL-001")
		load_two = SimpleNamespace(name="DL-002")
		vehicle = SimpleNamespace(name="KDA 123A", vuna_vehicle_category="Tanker")
		resolve_document.side_effect = [load_one, load_two, vehicle]
		estimate_transport_cost.side_effect = [
			{
				"cost_structure": "Union",
				"cost_structure_assignment": "Union Meru",
				"currency": "KES",
				"distance": 100,
				"distance_uom": "Kilometer",
				"distance_source": "Geographic Estimate",
				"marginal_cost": 10000,
				"fixed_cost": 500,
				"components": [{"component": "Fuel", "amount": 10000}],
				"warnings": [],
			},
			{
				"cost_structure": "Union",
				"cost_structure_assignment": "Union Meru",
				"currency": "KES",
				"distance": 150,
				"distance_uom": "Kilometer",
				"distance_source": "Geographic Estimate",
				"marginal_cost": 12000,
				"fixed_cost": 500,
				"components": [{"component": "Parking", "amount": 12000}],
				"warnings": [],
			},
		]

		result = estimate_transport_cost_for_loads(["DL-001", "DL-002"], "KDA 123A")

		self.assertEqual(result["distance"], 250)
		self.assertEqual(result["marginal_cost"], 22000)
		self.assertEqual(result["fixed_cost"], 500)
		self.assertEqual(len(result["components"]), 2)
		self.assertTrue(any("not a route-optimized" in warning for warning in result["warnings"]))

	def test_fuel_component_uses_distance_and_efficiency(self):
		component = SimpleNamespace(
			cost_component="Fuel",
			calculation_basis="Per Fuel Quantity",
			cost_nature="Variable",
			rate=185,
			rate_uom="Litre",
		)

		result = estimate_cost_component(component, self.context)

		self.assertEqual(result["quantity"], 60)
		self.assertEqual(result["amount"], 11100)

	def test_monthly_fixed_component_is_marked_separately(self):
		component = SimpleNamespace(
			cost_component="Monthly Contract",
			calculation_basis="Monthly Fixed",
			cost_nature="Fixed",
			flat_amount=250000,
		)

		result = estimate_cost_component(component, self.context)

		self.assertEqual(result["amount"], 250000)
		self.assertIn("Monthly Fixed", result["warnings"][0])

	def test_destination_rate_prefers_most_specific_geography(self):
		component = SimpleNamespace(cost_component="Trip Charge")
		profile = SimpleNamespace(
			destination_rates=[
				SimpleNamespace(territory="Nairobi", county=None, town=None, rate=15000),
				SimpleNamespace(territory="Nairobi", county="Nairobi", town="Kilimani", rate=18000),
			]
		)
		context = self.context
		context.destination_geographies = [
			SimpleNamespace(territory="Nairobi", county="Nairobi", town="Kilimani")
		]

		self.assertEqual(_destination_rate(component, context, profile), 18000)

	def test_destination_rate_requires_geography(self):
		component = SimpleNamespace(cost_component="Trip Charge")
		profile = SimpleNamespace(
			destination_rates=[SimpleNamespace(territory="Nairobi", county=None, town=None, rate=15000)]
		)
		context = self.context
		context.destination_geographies = []

		self.assertEqual(_destination_rate(component, context, profile), 0)

	def test_destination_rate_prefers_source_warehouse_specific_rate(self):
		component = SimpleNamespace(cost_component="Trip Charge")
		profile = SimpleNamespace(
			destination_rates=[
				SimpleNamespace(
					source_warehouse=None, territory="Nairobi", county=None, town=None, rate=15000
				),
				SimpleNamespace(
					source_warehouse="Meru Dispatch - YT",
					territory="Nairobi",
					county=None,
					town=None,
					rate=22000,
				),
			]
		)
		context = self.context
		context.source_warehouse = "Meru Dispatch - YT"
		context.destination_geographies = [SimpleNamespace(territory="Nairobi", county=None, town=None)]

		self.assertEqual(_destination_rate(component, context, profile), 22000)

	@patch("vuna_transport.services.costing.transport_cost_estimation_service.get_transport_uoms")
	@patch("vuna_transport.services.costing.transport_cost_estimation_service.require_company_access")
	@patch("vuna_transport.services.costing.transport_cost_estimation_service.require_document_permission")
	@patch("vuna_transport.services.costing.transport_cost_estimation_service.frappe.get_doc")
	def test_missing_profile_returns_warning_without_mutation(
		self, get_doc, _require_document_permission, _require_company_access, get_uoms
	):
		from vuna_transport.services.costing.transport_cost_estimation_service import estimate_transport_cost

		load = SimpleNamespace(
			doctype="Transport Load",
			name="DL-001",
			company="Yovuna Tech",
			dispatch_date="2026-09-09",
			estimated_distance=300,
			delivery_orders=[],
		)
		vehicle = SimpleNamespace(
			doctype="Vehicle",
			name="KDA 123A",
			company="Yovuna Tech",
			vuna_transport_cost_structure="Mileage",
			vuna_vehicle_category="8 Ton Truck",
		)
		get_doc.side_effect = [load, vehicle]
		get_uoms.return_value = SimpleNamespace(distance_uom="Kilometer")

		with patch(
			"vuna_transport.services.costing.transport_cost_estimation_service.frappe.get_all",
			return_value=[],
		):
			result = estimate_transport_cost("DL-001", "KDA 123A")

		self.assertEqual(result["estimated_full_cost"], 0)
		self.assertTrue(
			any("No active Cost Structure Assignment" in warning for warning in result["warnings"])
		)

	@patch("vuna_transport.services.costing.transport_cost_estimation_service.frappe.get_doc")
	@patch("vuna_transport.services.costing.transport_cost_estimation_service.frappe.get_all")
	def test_assignment_resolution_is_scoped_to_vehicle_cost_structure(self, get_all, get_doc):
		from vuna_transport.services.costing.transport_cost_estimation_service import (
			get_applicable_cost_structure_assignment,
		)

		vehicle = SimpleNamespace(
			name="KDA 123A",
			vuna_transport_cost_structure="Mileage",
			vuna_vehicle_category="8 Ton Truck",
			vuna_supplier=None,
		)
		get_all.return_value = [
			SimpleNamespace(
				name="Mileage Company Profile",
				company="Yovuna Tech",
				vehicle=None,
				supplier=None,
				vehicle_category=None,
				disabled=0,
				valid_from="2026-01-01",
				valid_to=None,
				docstatus=1,
			)
		]
		profile = SimpleNamespace(
			name="Mileage Company Profile",
			cost_structure="Mileage",
			company="Yovuna Tech",
			disabled=0,
			docstatus=1,
			valid_from="2026-01-01",
			valid_to=None,
		)
		get_doc.return_value = profile

		result = get_applicable_cost_structure_assignment(vehicle, "Yovuna Tech", "2026-09-10")

		self.assertIs(result, profile)
		get_all.assert_called_once_with(
			"Transport Cost Structure Assignment",
			filters={
				"company": "Yovuna Tech",
				"cost_structure": "Mileage",
				"disabled": 0,
				"docstatus": 1,
			},
			fields=["name", "vehicle", "supplier", "vehicle_category", "valid_from", "valid_to", "docstatus"],
		)
