import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.planning import dispatch_planning_service as service


class TestPlanningContinuation(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.source = self.enterContext(patch.object(service, "source"))
		self.source.doctype.return_value = "Transport Demand"
		self.source.field.side_effect = lambda field: field
		for name in ("require_doctype_permission", "require_company_access", "_add_delivery_locations"):
			self.enterContext(patch.object(service, name))
		for name in ("validate_configured_filters", "_planning_filters", "_get_order_metrics"):
			self.enterContext(patch.object(service, name, return_value={}))
		self.enterContext(patch.object(service, "validate_additional_filters", return_value=[]))
		self.enterContext(patch.object(service, "as_filter_conditions", return_value=[]))
		self.enterContext(patch.object(service, "_format_demand_row", side_effect=lambda row, metrics: row))
		self.enterContext(
			patch.object(service, "_filter_allocation_state", side_effect=lambda rows, state: rows)
		)
		self.enterContext(
			patch.object(service, "_filter_vehicle_category", side_effect=lambda rows, category: rows)
		)
		self.enterContext(
			patch.object(
				service, "_keep_selected_orders_visible", side_effect=lambda all_rows, rows, selected: rows
			)
		)
		self.enterContext(patch.object(service, "_warehouse_summaries", return_value=[]))

	def test_last_bounded_batch_stops_even_when_the_summary_pool_is_truncated(self):
		self.framework.get_list.return_value = [frappe._dict(name=f"TD-{i}") for i in range(3)]
		with patch.object(service, "MAX_SUMMARY_ORDERS", 2):
			result = service.get_planning_demand("Company", start=1, page_length=1)
		self.assertTrue(result["summary_truncated"])
		self.assertFalse(result["has_more"])
		self.assertEqual(result["next_start"], 2)
		self.assertEqual([row.name for row in result["orders"]], ["TD-1"])

	def test_next_offset_counts_returned_demands(self):
		self.framework.get_list.return_value = [frappe._dict(name=f"TD-{i}") for i in range(4)]
		result = service.get_planning_demand("Company", start=0, page_length=2)
		self.assertTrue(result["has_more"])
		self.assertEqual(result["next_start"], 2)

	def test_empty_result_is_terminal(self):
		self.framework.get_list.return_value = []
		result = service.get_planning_demand("Company", start=0, page_length=2)
		self.assertFalse(result["has_more"])
		self.assertEqual(result["next_start"], 0)


class TestPlanningSourceReferences(unittest.TestCase):
	def test_customer_summary_includes_the_sales_order_reference(self):
		self.assertIn("sales_order", service._delivery_order_fields())
		row = service._format_demand_row(frappe._dict(name="TD-1", sales_order="SO-1"), {})
		self.assertEqual(row["source_document_type"], "Sales Order")
		self.assertEqual(row["source_document"], "SO-1")

	def test_movement_context_preserves_the_actual_initiating_document(self):
		from vuna_transport.services.planning.transport_load_service import planning_demand_context

		for kind in ("Material Request", "Return Request", "Purchase Order"):
			with self.subTest(kind=kind):
				context = planning_demand_context(
					frappe._dict(source_document_type=kind, source_document="SOURCE-1")
				)
				self.assertEqual(context["source_document_type"], kind)
				self.assertEqual(context["source_document"], "SOURCE-1")
