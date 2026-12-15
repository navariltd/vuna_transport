"""Return Connections resolve vouchers, not a single request header or item rows."""

import inspect
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils.typing_validations import transform_parameter_types

from vuna_transport.services.execution import return_connections_service as service
from vuna_transport.vuna_transport.doctype.return_request.return_request_dashboard import get_data


class TestReturnConnections(TestCase):
	def setUp(self):
		self.request = SimpleNamespace(
			name="RR", company="Company", meta=SimpleNamespace(get_dashboard_data=get_data)
		)
		self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.request))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.stock = self.enterContext(
			patch.object(service, "_stock_entries", return_value=["SE-1", "SE-SHARED"])
		)
		self.standard = self.enterContext(
			patch.object(
				service,
				"standard_open_count",
				side_effect=lambda *args, **kwargs: {
					"count": {
						"external_links_found": [
							{"doctype": "Stock Entry", "count": 0},
							{"doctype": "Proof of Delivery", "count": 1},
						],
						"internal_links_found": [
							{"doctype": "Sales Invoice", "count": 1, "names": ["CREDIT"]}
						],
					},
					"timeline_data": "unchanged",
				},
			)
		)
		self.enterContext(patch.object(service, "get_filters_for", return_value=None))
		self.enterContext(
			patch.object(
				service.frappe,
				"throw",
				side_effect=lambda message: (_ for _ in ()).throw(ValueError(message)),
			)
		)

	def test_stock_badge_returns_explicit_names_and_leaves_other_connections_unchanged(self):
		result = service.get_open_count("Return Request", "RR")
		self.permission.assert_called_once_with(self.request, "read")
		badge = next(
			row for row in result["count"]["internal_links_found"] if row["doctype"] == "Stock Entry"
		)
		self.assertEqual(
			badge, {"doctype": "Stock Entry", "names": ["SE-1", "SE-SHARED"], "count": 2, "open_count": 0}
		)
		self.assertEqual(
			result["count"]["external_links_found"], [{"doctype": "Proof of Delivery", "count": 1}]
		)
		self.assertIn(
			{"doctype": "Sales Invoice", "count": 1, "names": ["CREDIT"]},
			result["count"]["internal_links_found"],
		)
		self.assertEqual(result["timeline_data"], "unchanged")

	def test_empty_badge_is_explicit_so_click_does_not_open_unfiltered_stock_entries(self):
		self.stock.return_value = []
		result = service.get_open_count("Return Request", "RR", items='["Stock Entry"]')
		badge = result["count"]["internal_links_found"][-1]
		self.assertEqual((badge["count"], badge["names"]), (0, []))

	def test_permission_denial_does_not_query_or_expose_stock_entries(self):
		self.permission.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			service.get_open_count("Return Request", "RR")
		self.standard.assert_not_called()
		self.stock.assert_not_called()

	def test_only_this_doctype_and_configured_connections_are_accepted(self):
		with self.assertRaises(ValueError):
			service.get_open_count("Sales Order", "RR")
		self.standard.reset_mock()
		service.get_open_count("Return Request", "RR", ["User", "Proof of Delivery"])
		self.standard.assert_called_once_with("Return Request", "RR", items=["Proof of Delivery"])
		self.stock.assert_not_called()

	def test_invalid_decoded_connection_types_are_rejected_before_querying_connections(self):
		# Strings pass the API type boundary; decoded values still need validation.
		for items in ('{"Stock Entry": 1}', "[{}]"):
			with self.subTest(items=items), self.assertRaises(ValueError):
				service.get_open_count("Return Request", "RR", items)
		self.standard.assert_not_called()
		self.stock.assert_not_called()

	def test_invalid_raw_connection_types_are_rejected_by_the_api_type_boundary(self):
		# Exercise Frappe's boundary explicitly, even outside its request/test runner.
		for items in ({"Stock Entry": 1}, [{}]):
			with self.subTest(items=items), self.assertRaises(frappe.FrappeTypeError):
				transform_parameter_types(
					inspect.unwrap(service.get_open_count),
					(),
					{"doctype": "Return Request", "name": "RR", "items": items},
				)
		self.permission.assert_not_called()
		self.standard.assert_not_called()
		self.stock.assert_not_called()

	def test_open_count_filters_only_the_resolved_same_company_vouchers(self):
		with (
			patch.object(service, "get_filters_for", return_value={"docstatus": 0}),
			patch.object(service.frappe, "get_list", return_value=["SE-1"]) as listing,
		):
			result = service.get_open_count("Return Request", "RR", ["Stock Entry"])
			self.assertEqual(result["count"]["internal_links_found"][-1]["open_count"], 1)
			self.assertEqual(
				listing.call_args.kwargs["filters"],
				{"docstatus": 0, "name": ["in", ["SE-1", "SE-SHARED"]], "company": "Company"},
			)


class TestStockEntrySources(TestCase):
	def test_no_stock_read_permission_returns_no_names_without_querying_vouchers(self):
		with (
			patch.object(service.frappe, "has_permission", return_value=False),
			patch.object(service.frappe, "get_all") as query,
		):
			self.assertEqual(service._stock_entries(SimpleNamespace(name="RR", company="Company")), [])
			query.assert_not_called()

	def test_header_legacy_and_shared_detail_links_are_deduplicated_and_permission_filtered(self):
		request = SimpleNamespace(name="RR", company="Company")
		# Run the real query-builder composition; stub only execution and permissions.
		query = frappe.qb.from_(frappe.qb.DocType("Stock Entry"))
		with (
			patch.object(service.frappe, "get_all", side_effect=[["HEADER", "SHARED"], ["LEGACY", None]]),
			patch.object(service.frappe.qb, "from_", return_value=query),
			patch.object(type(query), "run", return_value=["SHARED", "SPLIT", "HIDDEN", "OTHER-COMPANY"]),
			patch.object(
				service.frappe,
				"get_list",
				return_value=[
					frappe._dict(name="HEADER"),
					frappe._dict(name="LEGACY"),
					frappe._dict(name="SHARED"),
					frappe._dict(name="SPLIT"),
					frappe._dict(name="HIDDEN"),
				],
			) as listing,
			patch.object(
				service.frappe,
				"has_permission",
				side_effect=lambda *a, **kwargs: kwargs.get("doc") != "HIDDEN",
			),
		):
			self.assertEqual(service._stock_entries(request), ["HEADER", "LEGACY", "SHARED", "SPLIT"])
			filters = listing.call_args.kwargs["filters"]
			self.assertEqual(filters["company"], "Company")
			self.assertEqual(
				filters["name"][1], ["HEADER", "HIDDEN", "LEGACY", "OTHER-COMPANY", "SHARED", "SPLIT"]
			)
