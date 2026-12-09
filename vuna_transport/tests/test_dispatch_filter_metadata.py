"""Metadata-driven fields must be usable without weakening planning scope."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.planning import dispatch_filter_service as service
from vuna_transport.vuna_transport.doctype.dispatch_planning_filter.dispatch_planning_filter import (
	DispatchPlanningFilter,
)


class TestDispatchFilterMetadata(TestCase):
	def setUp(self):
		self.fields = [
			frappe._dict(fieldname=name, label=label, fieldtype=kind, options=options)
			for name, label, kind, options in (
				("custom_branch", "Delivery Branch", "Link", "Branch"),
				("custom_temperature", "Temperature", "Select", "Chilled\nFrozen"),
				("custom_fragile", "Fragile", "Check", None),
				("custom_rating", "Rating", "Int", None),
				("destination_address", "Destination Address", "Link", "Address"),
				("company", "Company", "Link", "Company"),
				("movement_type", "Movement", "Select", "Customer Delivery\nWarehouse Transfer"),
				("migration_archived", "Archived", "Check", None),
				("secret", "Secret", "Password", None),
				("items", "Items", "Table", "Transport Demand Item"),
				("layout", "Details", "Section Break", None),
				("dynamic", "Document", "Dynamic Link", "source_document_type"),
			)
		]
		self.fields += [
			frappe._dict(fieldname="hidden", label="Hidden", fieldtype="Data", hidden=1),
			frappe._dict(fieldname="virtual", label="Virtual", fieldtype="Data", is_virtual=1),
			frappe._dict(fieldname="restricted", label="Restricted", fieldtype="Data", permlevel=1),
		]
		self.meta = SimpleNamespace(
			fields=self.fields,
			get_permitted_fieldnames=lambda **kwargs: [
				field.fieldname for field in self.fields if field.fieldname != "restricted"
			],
		)
		self.enterContext(patch.object(service.frappe, "get_meta", return_value=self.meta))
		self.enterContext(patch.object(service.source, "doctype", return_value="Transport Demand"))
		self.rows = [
			frappe._dict(name=name, field_key=name, filter_label=None, sequence=10)
			for name in ("custom_branch", "custom_temperature", "custom_fragile", "custom_rating")
		]
		self.list = self.enterContext(patch.object(service.frappe, "get_list", return_value=self.rows))

	def test_custom_fields_supply_real_types_options_and_labels(self):
		definitions = {row["field_key"]: row for row in service.get_filter_definitions()}
		self.assertEqual(definitions["custom_branch"]["fieldtype"], "Link")
		self.assertEqual(definitions["custom_branch"]["options"], "Branch")
		self.assertEqual(definitions["custom_branch"]["label"], "Delivery Branch")
		self.assertEqual(definitions["custom_temperature"]["options"], "Chilled\nFrozen")

	def test_metadata_changes_are_seen_without_a_python_allowlist(self):
		self.fields.append(frappe._dict(fieldname="custom_new", label="New", fieldtype="Data"))
		self.assertIn("custom_new", service.eligible_filter_fields())
		self.fields[0].options = "Territory"
		self.assertEqual(service.get_field_definition("custom_branch")["options"], "Territory")

	def test_protected_hidden_virtual_child_and_unreadable_fields_are_excluded(self):
		fields = service.eligible_filter_fields()
		for field in (
			"company",
			"movement_type",
			"migration_archived",
			"secret",
			"items",
			"layout",
			"dynamic",
			"hidden",
			"virtual",
			"restricted",
		):
			with self.subTest(field=field):
				self.assertNotIn(field, fields)

	def test_legacy_aliases_keep_working_with_canonical_metadata(self):
		self.rows[:] = [
			frappe._dict(name="address", field_key="delivery_address", filter_label="Deliver to", sequence=1)
		]
		definition = service.get_filter_definitions()[0]
		self.assertEqual(definition["options"], "Address")
		self.assertEqual(definition["label"], "Deliver to")
		self.assertEqual(
			service.configured_filter_conditions({"delivery_address": "ADDRESS"}),
			[["Transport Demand", "destination_address", "=", "ADDRESS"]],
		)

	def test_check_filters_have_unset_yes_and_no_and_preserve_zero(self):
		definition = next(
			row for row in service.get_filter_definitions() if row["field_key"] == "custom_fragile"
		)
		self.assertEqual(definition["fieldtype"], "Select")
		self.assertEqual([option["value"] for option in definition["options"]], ["", "1", "0"])
		values = service.validate_configured_filters("Company", {"custom_fragile": 0, "custom_rating": 0})
		self.assertEqual(values, {"custom_fragile": 0, "custom_rating": 0})
		with self.assertRaises(frappe.ValidationError):
			service.validate_configured_filters("Company", {"custom_fragile": "anything"})

	def test_tampered_operators_unknown_and_unconfigured_keys_are_rejected(self):
		for values in (
			{"custom_branch": ["!=", "Branch"]},
			{"custom_branch": {"like": "%"}},
			{"company": "Other"},
			{"unknown": "x"},
			{"destination_address": "Address"},
		):
			with self.subTest(values=values), self.assertRaises(frappe.ValidationError):
				service.validate_configured_filters("Company", values)

	def test_deleted_custom_fields_disappear_and_stale_requests_are_rejected(self):
		self.fields[:] = [field for field in self.fields if field.fieldname != "custom_branch"]
		self.assertNotIn("custom_branch", [row["field_key"] for row in service.get_filter_definitions()])
		with self.assertRaises(frappe.ValidationError):
			service.validate_configured_filters("Company", {"custom_branch": "BRANCH"})

	def test_configured_custom_field_can_be_saved_without_freezing_the_metadata_label(self):
		doc = SimpleNamespace(field_key="custom_branch", filter_label="", disabled=0, name="CONFIG")
		with patch.object(frappe, "get_all", return_value=[]):
			DispatchPlanningFilter.validate(doc)
		self.assertEqual(doc.filter_label, "")
		self.fields[0].label = "Renamed Branch"
		definition = next(
			row for row in service.get_filter_definitions() if row["field_key"] == "custom_branch"
		)
		self.assertEqual(definition["label"], "Renamed Branch")
		doc.field_key = "company"
		with self.assertRaises(frappe.ValidationError):
			DispatchPlanningFilter.validate(doc)

	def test_alias_and_canonical_fields_cannot_create_duplicate_active_controls(self):
		doc = SimpleNamespace(field_key="destination_address", filter_label="", disabled=0, name="CONFIG")
		with patch.object(frappe, "get_all", return_value=["delivery_address"]):
			with self.assertRaises(frappe.ValidationError):
				DispatchPlanningFilter.validate(doc)

	def test_custom_field_reaches_customer_depot_supplier_and_suggestion_queries(self):
		from vuna_transport.services.planning import dispatch_planning_service as planner
		from vuna_transport.services.planning import load_suggestion_service as suggestions
		from vuna_transport.services.planning import supplier_load_service as supplier
		from vuna_transport.services.planning import transport_load_service as transfers

		queries = []

		def get_list(doctype, **kwargs):
			if doctype == "Dispatch Planning Filter":
				return self.rows
			queries.append(kwargs["filters"])
			return []

		self.list.side_effect = get_list
		with (
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(service.source, "native_customer_demand_enabled", return_value=True),
			patch.object(planner, "require_doctype_permission"),
			patch.object(planner, "require_company_access"),
			patch.object(planner, "_get_order_metrics", return_value={}),
			patch.object(transfers, "require_doctype_permission"),
			patch.object(transfers, "require_company_access"),
			patch.object(supplier, "require_company_access"),
			patch("vuna_transport.services.shared.security_service.require_doctype_permission"),
		):
			values = {"custom_branch": "BRANCH"}
			planner.get_planning_demand("Company", planning_filters=values)
			suggestions._get_plannable_orders("Company", planning_filters=values)
			transfers.get_transfer_planning_items("Company", planning_filters=values)
			supplier.get_planning_items("Company", planning_filters=values)
		self.assertEqual(len(queries), 4)
		for conditions in queries:
			self.assertIn(["Transport Demand", "custom_branch", "=", "BRANCH"], conditions)
			self.assertTrue(any(row[-3:] == ["company", "=", "Company"] for row in conditions))

	def test_field_browser_uses_server_source_and_enforces_permissions(self):
		from vuna_transport.vuna_transport.doctype.dispatch_planning_filter.dispatch_planning_filter import (
			get_available_fields,
		)

		with patch(
			"vuna_transport.services.shared.security_service.require_doctype_permission"
		) as permission:
			result = get_available_fields()
		self.assertEqual(result["doctype"], "Transport Demand")
		self.assertIn("custom_branch", [row["fieldname"] for row in result["fields"]])
		self.assertEqual(permission.call_args_list[0].args, ("Dispatch Planning Filter", "read"))
		self.assertEqual(permission.call_args_list[1].args, ("Transport Demand", "read"))

	def test_legacy_site_uses_its_own_metadata_without_native_alias_rewriting(self):
		with patch.object(service.source, "doctype", return_value="Delivery Order"):
			self.assertEqual(service.canonical_filter_field("delivery_address"), "delivery_address")
			self.assertEqual(
				service.configured_filter_conditions({"custom_branch": "B"}),
				[["Delivery Order", "custom_branch", "=", "B"]],
			)
