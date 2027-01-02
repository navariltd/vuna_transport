"""Connections must resolve real lineage, not route to unfiltered lists."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import transport_connections_service as service


class Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestTransportConnections(TestCase):
	def setUp(self):
		self.doc = Doc(
			doctype="Delivery Note",
			name="DN",
			company="Company",
			meta=SimpleNamespace(
				get_dashboard_data=lambda: {
					"transactions": [
						{"items": ["Sales Order", "Return Request", "Transport Load", "Vehicle Allocation"]}
					]
				}
			),
		)
		self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.doc))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.relationships = self.enterContext(
			patch.object(
				service,
				"_relationships",
				return_value={"Transport Load": {"TL-A", "TL-B"}, "Vehicle Allocation": {"VA"}},
			)
		)
		self.visible = self.enterContext(
			patch.object(
				service, "_visible_names", side_effect=lambda doctype, names, company: sorted(set(names))
			)
		)
		self.enterContext(patch.object(service, "get_filters_for", return_value=None))
		self.standard = self.enterContext(
			patch.object(
				service,
				"standard_open_count",
				side_effect=lambda *args, **kwargs: {
					"count": {
						"external_links_found": [{"doctype": "Return Request", "count": 1}],
						"internal_links_found": [{"doctype": "Sales Order", "names": ["SO"], "count": 1}],
					},
					"timeline_data": "preserved",
				},
			)
		)

	def test_consolidated_note_returns_all_loads_and_allocation_without_losing_standard_connections(self):
		result = service.get_open_count("Delivery Note", "DN")
		self.permission.assert_called_once_with(self.doc, "read")
		self.standard.assert_called_once_with("Delivery Note", "DN", items=["Return Request", "Sales Order"])
		badges = {row["doctype"]: row for row in result["count"]["internal_links_found"]}
		self.assertEqual(
			badges["Transport Load"],
			{"doctype": "Transport Load", "names": ["TL-A", "TL-B"], "count": 2, "open_count": 0},
		)
		self.assertEqual(badges["Vehicle Allocation"]["names"], ["VA"])
		self.assertEqual(badges["Sales Order"]["names"], ["SO"])
		self.assertEqual(result["count"]["external_links_found"], [{"doctype": "Return Request", "count": 1}])
		self.assertEqual(result["timeline_data"], "preserved")

	def test_empty_result_is_an_explicit_internal_link_not_an_unfiltered_list(self):
		self.relationships.return_value = {}
		result = service.get_open_count("Delivery Note", "DN", '["Transport Load"]')
		self.assertEqual(
			result["count"]["internal_links_found"][-1],
			{"doctype": "Transport Load", "names": [], "count": 0, "open_count": 0},
		)

	def test_source_permission_denial_prevents_any_relationship_discovery(self):
		self.permission.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			service.get_open_count("Delivery Note", "DN")
		self.relationships.assert_not_called()
		self.standard.assert_not_called()

	def test_unrequested_and_unconfigured_types_are_not_resolved(self):
		service.get_open_count("Delivery Note", "DN", ["User", "Return Request"])
		self.relationships.assert_not_called()
		self.standard.assert_called_once_with("Delivery Note", "DN", items=["Return Request"])

	def test_target_names_apply_company_list_and_document_read_permissions(self):
		with (
			patch.object(service.frappe, "get_list", return_value=["TL-VISIBLE", "TL-HIDDEN"]) as query,
			patch.object(
				service.frappe, "has_permission", side_effect=lambda dt, kind, doc=None: doc != "TL-HIDDEN"
			),
		):
			result = ORIGINAL_VISIBLE_NAMES("Transport Load", {"TL-VISIBLE", "TL-HIDDEN"}, "Company")
		self.assertEqual(result, ["TL-VISIBLE"])
		self.assertEqual(query.call_args.kwargs["filters"]["company"], "Company")

	def test_no_target_read_permission_returns_no_names_or_queries(self):
		with (
			patch.object(service.frappe, "has_permission", return_value=False),
			patch.object(service.frappe, "get_list") as query,
		):
			self.assertEqual(ORIGINAL_VISIBLE_NAMES("Transport Load", {"TL"}, "Company"), [])
			query.assert_not_called()

	def test_bad_connection_arguments_are_rejected_before_counting(self):
		with patch.object(service.frappe, "throw", side_effect=ValueError):
			for kind, items in (("Customer", None), ("Delivery Note", "{}"), ("Delivery Note", "[{}]")):
				with self.subTest(kind=kind, items=items), self.assertRaises(ValueError):
					service.get_open_count(kind, "DN", items)
		self.standard.assert_not_called()

	def test_allocation_hub_view_stays_with_selected_notes_not_all_notes_from_shared_loads(self):
		doc = Doc(
			doctype="Vehicle Allocation",
			transport_handover="HUB",
			handover_notes=[frappe._dict(delivery_note="DN-SELECTED")],
		)
		with patch(
			"vuna_transport.services.execution.handover_allocation_service.note_load_names",
			return_value=["TL"],
		) as lookup:
			result = ORIGINAL_RELATIONSHIPS(doc)
		self.assertEqual(result, {"Transport Load": {"TL"}, "Delivery Note": {"DN-SELECTED"}})
		lookup.assert_called_once_with(["DN-SELECTED"])


ORIGINAL_RELATIONSHIPS = service._relationships
ORIGINAL_VISIBLE_NAMES = service._visible_names
