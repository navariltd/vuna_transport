"""Creation leaves the final loading warehouse to the planner, not source defaults."""

import unittest
from unittest.mock import Mock, patch

from vuna_transport.services.planning import delivery_load_service as sales
from vuna_transport.services.planning import load_suggestion_service as suggestions
from vuna_transport.services.planning import transport_load_service as demands


class TestLoadCreationWarehouseChoice(unittest.TestCase):
	def load(self):
		load = Mock(source_warehouse="Inherited Warehouse")
		load.name = "TL-NEW"

		def assert_blank():
			self.assertIsNone(load.source_warehouse)

		load.insert.side_effect = assert_blank
		return load

	def test_dispatch_creation_clears_warehouse_even_with_planning_filter(self):
		load = self.load()
		allocations = [{"transport_demand": "TD", "transport_demand_item": "ITEM", "allocated_quantity": 1}]
		with (
			patch.object(sales, "require_doctype_permission"),
			patch.object(sales, "build_delivery_load_from_allocations", return_value=load) as build,
		):
			self.assertEqual(
				sales.create_delivery_load_from_plan(allocations, "Truck", "Planning Warehouse"), "TL-NEW"
			)
		build.assert_called_once_with(allocations, "Truck", source_warehouse="Planning Warehouse")
		load.insert.assert_called_once()

	def test_demand_creation_clears_inherited_warehouse(self):
		load = self.load()
		with (
			patch.object(demands, "require_doctype_permission"),
			patch.object(demands, "build_transport_load_from_demands", return_value=load),
		):
			self.assertEqual(
				demands.create_transport_load_from_demands(
					[{"transport_demand": "TD"}], "Planning Warehouse"
				),
				"TL-NEW",
			)
		load.insert.assert_called_once()

	def test_ranked_customer_suggestion_does_not_commit_its_stock_snapshot_warehouse(self):
		load = self.load()
		with (
			patch.object(suggestions, "require_doctype_permission"),
			patch.object(suggestions, "build_delivery_load_from_allocations", return_value=load),
		):
			name = suggestions.create_delivery_load_from_suggestion(
				{
					"vehicle_category": "Truck",
					"source_warehouse": "Stock Snapshot",
					"allocations": [{"transport_demand": "TD"}],
				}
			)
		self.assertEqual(name, "TL-NEW")
		load.insert.assert_called_once()
