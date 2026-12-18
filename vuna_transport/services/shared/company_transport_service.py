"""Company-owned transport policy; site credentials and quotas remain shared."""

import frappe
from frappe import _
from frappe.utils import cint

ENABLE = "vuna_transport_enabled"
SOURCES = "vuna_transport_demand_sources"
TRANSIT = "vuna_default_transit_warehouse"
RETURNS = "vuna_default_return_warehouse"
DIRECT_DISPATCH = "vuna_allow_dispatch_without_loading_scan"


def company_settings(company):
	return frappe.get_cached_doc("Company", company) if company else None


def transport_enabled(company):
	settings = company_settings(company)
	return bool(settings and cint(settings.get(ENABLE)))


def require_transport_enabled(company):
	if not transport_enabled(company):
		frappe.throw(_("Enable Transport on Company {0} before creating transport work.").format(company))


def guard_new_work(doc, method=None):
	"""An opt-out stops new planning, not completion/cancellation of existing work."""
	# Standard ERPNext Delivery Trips without Vuna lineage remain available.
	if doc.doctype == "Delivery Trip" and not (
		doc.get("vuna_vehicle_allocation")
		or doc.get("vuna_delivery_load")
		or any(row.get("vuna_delivery_load") for row in doc.get("delivery_stops") or [])
	):
		return
	require_transport_enabled(doc.get("company"))


def validate_work_company(doc, method=None):
	"""Run after controller validation, which can derive Company from selected loads."""
	previous = doc.get_doc_before_save()
	if doc.is_new() or (previous and previous.company != doc.company):
		guard_new_work(doc)


def validate_sources(rows):
	from vuna_transport.services.demand.source_policy_service import SUPPORTED_SOURCES

	seen = set()
	for row in rows:
		if row.source_document_type not in SUPPORTED_SOURCES or row.source_document_type in seen:
			frappe.throw(_("Transport Demand Sources must be supported and unique."))
		seen.add(row.source_document_type)
		if row.creation_mode not in ("Manual", "Automatic"):
			frappe.throw(_("Choose Manual or Automatic demand creation."))
		if row.get("required_workflow_state") and not frappe.get_meta(row.source_document_type).has_field(
			"workflow_state"
		):
			frappe.throw(
				_("Configure a workflow on {0} before selecting a required workflow state.").format(
					row.source_document_type
				)
			)
		if row.source_document_type != "Sales Order" and row.get("auto_submit_delivery_orders"):
			frappe.throw(_("Only Sales Orders generate Delivery Orders."))


def validate_company(doc, method=None):
	if doc.is_new():
		doc.vuna_transport_settings_migrated = 1
	validate_sources(doc.get(SOURCES) or [])
	for field, transit in ((TRANSIT, True), (RETURNS, False)):
		if not doc.get(field):
			continue
		previous = doc.get_doc_before_save()
		if previous and previous.get(field) == doc.get(field):
			continue
		warehouse = frappe.get_cached_doc("Warehouse", doc.get(field))
		if (
			warehouse.company != doc.name
			or warehouse.disabled
			or warehouse.is_group
			or (warehouse.warehouse_type == "Transit") != transit
		):
			frappe.throw(
				_("{0} must be an active, non-group {1} warehouse in this company.").format(
					doc.meta.get_field(field).label, _("Transit") if transit else _("receiving")
				)
			)
	from vuna_transport.services.execution.vehicle_inventory_service import validate_default_warehouse

	validate_default_warehouse(doc, fieldname=TRANSIT)


def ensure_company_fields():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	meta = frappe.get_meta("Company")
	# Keep the new tab after the standard layout, without relocating existing fields.
	anchor = next(
		field.fieldname for field in reversed(meta.fields) if not field.fieldname.startswith("vuna_")
	)
	fields = [
		{
			"fieldname": "vuna_transport_tab",
			"fieldtype": "Tab Break",
			"label": "Transport",
			"insert_after": anchor,
		},
		{"fieldname": ENABLE, "fieldtype": "Check", "label": "Enable Transport", "default": "0"},
		{
			"fieldname": "vuna_transport_defaults_section",
			"fieldtype": "Section Break",
			"label": "Warehouse Defaults",
			"depends_on": f"eval:doc.{ENABLE}",
		},
		{
			"fieldname": TRANSIT,
			"fieldtype": "Link",
			"label": "Default Transit Warehouse",
			"options": "Warehouse",
		},
		{"fieldname": "vuna_transport_defaults_column", "fieldtype": "Column Break"},
		{
			"fieldname": RETURNS,
			"fieldtype": "Link",
			"label": "Default Return Warehouse",
			"options": "Warehouse",
		},
		{
			"fieldname": "vuna_transport_dispatch_section",
			"fieldtype": "Section Break",
			"label": "Dispatch",
			"depends_on": f"eval:doc.{ENABLE}",
		},
		{
			"fieldname": DIRECT_DISPATCH,
			"fieldtype": "Check",
			"label": "Allow Dispatch Without Loading Scan",
			"default": "0",
		},
		{
			"fieldname": "vuna_transport_sources_section",
			"fieldtype": "Section Break",
			"label": "Demand Generation",
			"depends_on": f"eval:doc.{ENABLE}",
		},
		{
			"fieldname": SOURCES,
			"fieldtype": "Table",
			"label": "Demand Sources",
			"options": "Transport Demand Source",
		},
		{
			"fieldname": "vuna_transport_settings_migrated",
			"fieldtype": "Check",
			"default": "0",
			"hidden": 1,
			"read_only": 1,
		},
	]
	for index, field in enumerate(fields):
		field["module"] = "Vuna Transport"
		if index:
			field["insert_after"] = fields[index - 1]["fieldname"]
	create_custom_fields({"Company": fields})


def migrate_company_settings():
	"""Copy legacy choices once. Never assign a warehouse to another company."""
	ensure_company_fields()
	legacy = frappe.get_single("Transport Settings")
	from vuna_transport.services.demand.source_policy_service import SUPPORTED_SOURCES, get_source_policy

	for name in frappe.get_all("Company", pluck="name"):
		doc = frappe.get_doc("Company", name)
		if doc.get("vuna_transport_settings_migrated"):
			continue
		# Explicit company configuration wins over the inherited site defaults.
		configured = bool(
			doc.get(ENABLE)
			or doc.get(SOURCES)
			or doc.get(TRANSIT)
			or doc.get(RETURNS)
			or doc.get(DIRECT_DISPATCH)
		)
		if not configured:
			doc.set(ENABLE, cint(legacy.enabled))
			doc.set(DIRECT_DISPATCH, cint(legacy.get("allow_dispatch_without_loading_scan")))
			for kind in SUPPORTED_SOURCES:
				policy = get_source_policy(kind)
				policy.pop("company_enabled", None)
				row = next(
					(row for row in legacy.get("demand_sources") or [] if row.source_document_type == kind),
					None,
				)
				policy.enabled = (
					bool(row.enabled)
					if row
					else bool(
						not legacy.get("demand_sources") and kind in ("Sales Order", "Material Request")
					)
				)
				doc.append(SOURCES, {"source_document_type": kind, **policy})
			for old, new in (("default_transit_warehouse", TRANSIT), ("default_return_warehouse", RETURNS)):
				warehouse = legacy.get(old)
				if warehouse and frappe.db.get_value("Warehouse", warehouse, "company") == name:
					doc.set(new, warehouse)
		# Migration changes configuration only, not stock or existing operational records.
		doc.set("vuna_transport_settings_migrated", 1)
		doc.db_update()
		doc.update_children()
		frappe.clear_document_cache("Company", name)
