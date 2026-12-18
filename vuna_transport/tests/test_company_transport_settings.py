"""Company isolation, opt-out and upgrade preservation are operational boundaries."""

import unittest
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.demand import source_policy_service as policies
from vuna_transport.services.shared import company_transport_service as service


class Company(frappe._dict):
	def set(self, key, value):
		self[key] = value

	def append(self, key, value):
		self.setdefault(key, []).append(frappe._dict(value))

	def db_update(self):
		pass

	def update_children(self):
		pass


class TestCompanyTransportPolicy(unittest.TestCase):
	def setUp(self):
		self.site = frappe._dict(enabled=1, demand_sources=[])
		self.first = frappe._dict(
			vuna_transport_enabled=1,
			vuna_transport_demand_sources=[
				frappe._dict(
					source_document_type="Sales Order",
					enabled=1,
					creation_mode="Automatic",
					auto_submit_demand=1,
				),
			],
		)
		self.second = frappe._dict(
			vuna_transport_enabled=0, vuna_transport_demand_sources=self.first.vuna_transport_demand_sources
		)
		self.enterContext(patch.object(policies.frappe, "get_cached_doc", return_value=self.site))
		self.enterContext(
			patch.object(
				service,
				"company_settings",
				side_effect=lambda name: {"A": self.first, "B": self.second}.get(name),
			)
		)

	def test_one_company_can_generate_automatically_without_opting_in_another(self):
		self.assertTrue(policies.get_source_policy("Sales Order", "A").enabled)
		self.assertEqual(policies.get_source_policy("Sales Order", "A").creation_mode, "Automatic")
		self.assertFalse(policies.get_source_policy("Sales Order", "B").enabled)
		self.assertEqual(
			policies.automatically_create_from_source(
				frappe._dict(
					doctype="Sales Order",
					company="B",
					docstatus=1,
				)
			),
			[],
		)

	def test_missing_company_source_is_disabled_not_inherited_from_site(self):
		self.assertFalse(policies.get_source_policy("Material Request", "A").enabled)

	def test_site_emergency_switch_still_disables_generation(self):
		self.site.enabled = 0
		self.assertFalse(policies.get_source_policy("Sales Order", "A").enabled)

	def test_new_planning_documents_cannot_bypass_company_opt_out(self):
		with patch.object(service.frappe, "throw", side_effect=ValueError):
			for kind in ("Transport Demand", "Transport Load", "Vehicle Allocation", "Delivery Trip"):
				with self.subTest(kind=kind), self.assertRaises(ValueError):
					service.guard_new_work(
						frappe._dict(doctype=kind, company="B", vuna_vehicle_allocation="VA")
					)

	def test_standard_erpnext_trip_is_not_blocked(self):
		service.guard_new_work(frappe._dict(doctype="Delivery Trip", company="B", delivery_stops=[]))

	def test_existing_work_is_not_blocked_after_opt_out_but_company_changes_are_checked(self):
		doc = Mock()
		doc.is_new.return_value = False
		doc.company = "B"
		doc.get_doc_before_save.return_value = frappe._dict(company="B")
		with patch.object(service, "guard_new_work") as guard:
			service.validate_work_company(doc)
			guard.assert_not_called()
			doc.get_doc_before_save.return_value = frappe._dict(company="A")
			service.validate_work_company(doc)
			guard.assert_called_once_with(doc)

	def test_new_work_is_checked_after_controller_has_resolved_its_company(self):
		doc = Mock()
		doc.is_new.return_value = True
		with patch.object(service, "guard_new_work") as guard:
			service.validate_work_company(doc)
			guard.assert_called_once_with(doc)

	def test_manual_source_creation_is_blocked_but_existing_demand_validation_can_finish(self):
		source = frappe._dict(doctype="Sales Order", company="B")
		with patch.object(policies.frappe, "throw", side_effect=ValueError):
			with self.assertRaises(ValueError):
				policies.require_source_enabled(source)
			policies.require_source_enabled(source, existing=True)

	def test_policy_endpoint_checks_company_permission_before_reading_settings(self):
		with (
			patch("vuna_transport.services.shared.security_service.require_doctype_permission"),
			patch(
				"vuna_transport.services.shared.security_service.require_company_access",
				side_effect=frappe.PermissionError,
			),
			self.assertRaises(frappe.PermissionError),
		):
			policies.get_transport_source_policy("Sales Order", company="A")

	def test_warehouse_retirement_checks_company_defaults(self):
		from vuna_transport.services.shared import master_lifecycle_service as lifecycle

		with patch.object(lifecycle, "frappe") as framework:
			framework.get_all.return_value = ["A"]
			framework.throw.side_effect = lambda message, *args, **kwargs: (_ for _ in ()).throw(
				ValueError(message)
			)
			with self.assertRaisesRegex(ValueError, "Company"):
				lifecycle.guard_warehouse_removal(frappe._dict(name="GIT"))


class TestCompanyTransportMigration(unittest.TestCase):
	def test_migration_is_idempotent_company_safe_and_preserves_explicit_configuration(self):
		first, second = Company(name="A"), Company(name="B")
		configured = Company(
			name="C",
			vuna_transport_demand_sources=[frappe._dict(source_document_type="Purchase Order", enabled=1)],
		)
		companies = {"A": first, "B": second, "C": configured}
		legacy = frappe._dict(
			enabled=1,
			allow_dispatch_without_loading_scan=1,
			default_transit_warehouse="GIT-A",
			default_return_warehouse="RET-B",
			demand_sources=[],
		)
		with (
			patch.object(service, "ensure_company_fields"),
			patch.object(service.frappe, "get_single", return_value=legacy),
			patch.object(service.frappe, "get_all", return_value=list(companies)),
			patch.object(service.frappe, "get_doc", side_effect=lambda kind, name: companies[name]),
			patch.object(
				service.frappe.db,
				"get_value",
				side_effect=lambda kind, name, field: "A" if name == "GIT-A" else "B",
			),
			patch.object(service.frappe, "clear_document_cache"),
			patch.object(
				policies, "get_source_policy", return_value=frappe._dict(enabled=True, creation_mode="Manual")
			),
		):
			service.migrate_company_settings()
			self.assertEqual(first.vuna_default_transit_warehouse, "GIT-A")
			self.assertIsNone(first.vuna_default_return_warehouse)
			self.assertEqual(second.vuna_default_return_warehouse, "RET-B")
			self.assertIsNone(second.vuna_default_transit_warehouse)
			self.assertEqual(len(first.vuna_transport_demand_sources), 4)
			self.assertIsNone(configured.vuna_transport_enabled)
			self.assertEqual(len(configured.vuna_transport_demand_sources), 1)
			first.vuna_transport_enabled = 0
			legacy.enabled = 1
			service.migrate_company_settings()
			self.assertEqual(first.vuna_transport_enabled, 0)
			self.assertEqual(len(first.vuna_transport_demand_sources), 4)

	def test_company_defaults_reject_cross_company_warehouse(self):
		company = Mock()
		company.name = "A"
		company.get.side_effect = lambda field: "WH-B" if field == service.TRANSIT else None
		company.get_doc_before_save.return_value = None
		with (
			patch.object(service.frappe, "get_cached_doc", return_value=frappe._dict(company="B")),
			patch.object(service.frappe, "throw", side_effect=ValueError),
			self.assertRaises(ValueError),
		):
			service.validate_company(company)
