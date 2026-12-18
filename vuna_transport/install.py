"""Installation helpers for Vuna Transport."""

import frappe

DEFAULT_TRANSPORT_UOMS = {
	"default_weight_uom": "Kg",
	"default_volume_uom": "Cubic Meter",
	"default_distance_uom": "Kilometer",
}

DEFAULT_DISPATCH_SCAN_ROLES = {
	"allowed_loaded_scan_roles": ("Transport Manager",),
	"allowed_dispatched_scan_roles": ("Transport Dispatcher",),
}

LEGACY_DEFAULT_DISPATCH_SCAN_ROLES = {
	"allowed_loaded_scan_roles": {"Transport Dispatcher", "Transport Manager"},
	"allowed_dispatched_scan_roles": {"Transport Dispatcher", "Transport Manager"},
}


def after_install():
	from vuna_transport.services.execution.driver_stock_policy import initialize_driver_stock_policy

	ensure_item_transport_requirement()
	ensure_sales_invoice_return_reference()
	ensure_vehicle_inventory()
	ensure_inspection_transfer_fields()
	ensure_sales_order_transport_progress()
	ensure_other_source_transport_progress()
	ensure_transport_uoms()
	normalize_transport_cost_natures()
	ensure_transport_demand_sources()
	from vuna_transport.services.shared.company_transport_service import migrate_company_settings

	migrate_company_settings()
	ensure_dispatch_scan_roles()
	ensure_delivery_methods()
	initialize_driver_stock_policy()
	from vuna_transport.services.planning.source_transport_progress_service import backfill_progress

	backfill_progress()
	from vuna_transport.services.planning.source_transport_progress_service import backfill_other_sources

	backfill_other_sources()


def ensure_sales_order_transport_progress():
	_ensure_source_transport_progress("Sales Order")


def ensure_other_source_transport_progress():
	for kind in ("Material Request", "Purchase Order", "Return Request"):
		_ensure_source_transport_progress(kind)


def _ensure_source_transport_progress(kind):
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	fields = [
		{
			"fieldname": "vuna_transport_progress_tab",
			"fieldtype": "Tab Break",
			"label": "Transport Progress",
			"insert_after": "receipt_outcomes" if kind == "Return Request" else "connections_tab",
			"depends_on": "eval:!doc.__islocal && doc.material_request_type == 'Material Transfer'"
			if kind == "Material Request"
			else "eval:!doc.__islocal",
		},
		{
			"fieldname": "vuna_transport_progress_html",
			"fieldtype": "HTML",
			"label": "Transport Progress",
			"insert_after": "vuna_transport_progress_tab",
		},
	]
	previous = "vuna_transport_progress_html"
	for fieldname, fieldtype, label in (
		("vuna_transport_planning_status", "Data", "Transport Planning Status"),
		("vuna_transport_execution_status", "Data", "Transport Execution Status"),
		("vuna_transport_progress_data", "Long Text", "Transport Progress Data"),
		("vuna_transport_progress_updated_on", "Datetime", "Transport Progress Updated On"),
	):
		fields.append(
			{
				"fieldname": fieldname,
				"fieldtype": fieldtype,
				"label": label,
				"insert_after": previous,
				"read_only": 1,
				"hidden": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
			}
		)
		previous = fieldname
	for field in fields:
		field["module"] = "Vuna Transport"
	create_custom_fields({kind: fields})


def ensure_inspection_transfer_fields():
	"""Install row-level inspection lineage without replacing existing custom fields."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Stock Entry": [
				{
					"fieldname": "vuna_inspection_transfer",
					"fieldtype": "Check",
					"label": "Inspection Transfer",
					"hidden": 1,
					"read_only": 1,
					"no_copy": 0,
					"module": "Vuna Transport",
				}
			],
			"Stock Entry Detail": [
				{
					"fieldname": "vuna_return_inspection",
					"fieldtype": "Link",
					"label": "Return Inspection",
					"options": "Return Inspection",
					"read_only": 1,
					"no_copy": 0,
					"search_index": 1,
					"module": "Vuna Transport",
				},
				{
					"fieldname": "vuna_return_inspection_result",
					"fieldtype": "Data",
					"label": "Inspection Result Row",
					"hidden": 1,
					"read_only": 1,
					"no_copy": 0,
					"module": "Vuna Transport",
				},
			],
		}
	)


def ensure_vehicle_inventory():
	from vuna_transport.services.execution.vehicle_inventory_service import ensure_vehicle_inventory as setup

	setup()


def ensure_sales_invoice_return_reference():
	"""Install only the return backlink, preserving other invoice customizations."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Sales Invoice": [
				{
					"fieldname": "vuna_return_request",
					"fieldtype": "Link",
					"label": "Return Request",
					"options": "Return Request",
					"read_only": 1,
					"no_copy": 1,
					"depends_on": "eval:doc.is_return",
					"insert_after": "return_against",
					"module": "Vuna Transport",
				}
			]
		},
		ignore_validate=True,
	)
	ensure_return_followup_fields()


def ensure_return_followup_fields():
	"""Source-specific, read-only provenance on commercial follow-up documents."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	fields = {}
	for kind in ("Sales Invoice", "Sales Order", "Payment Entry", "Stock Entry"):
		fields[kind] = [
			{
				"fieldname": "vuna_return_source_type",
				"fieldtype": "Select",
				"label": "Return Source Type",
				"options": "\nDelivery Note\nSales Invoice\nStock Entry",
				"read_only": 1,
				"no_copy": 1,
				"hidden": 1,
				"module": "Vuna Transport",
			},
			{
				"fieldname": "vuna_return_source",
				"fieldtype": "Dynamic Link",
				"label": "Original Return Source",
				"options": "vuna_return_source_type",
				"read_only": 1,
				"no_copy": 1,
				"depends_on": "eval:doc.vuna_return_request",
				"module": "Vuna Transport",
			},
		]
		if kind in ("Sales Order", "Payment Entry"):
			fields[kind].append(
				{
					"fieldname": "vuna_return_request",
					"fieldtype": "Link",
					"label": "Return Request",
					"options": "Return Request",
					"read_only": 1,
					"no_copy": 1,
					"module": "Vuna Transport",
				}
			)
	fields["Sales Invoice"].append(
		{
			"fieldname": "vuna_return_purpose",
			"fieldtype": "Select",
			"label": "Return Purpose",
			"options": "\nPhysical Return\nCredit",
			"read_only": 1,
			"no_copy": 1,
			"module": "Vuna Transport",
		}
	)
	fields["Payment Entry"].append(
		{
			"fieldname": "vuna_return_credit_note",
			"fieldtype": "Link",
			"label": "Return Credit Note",
			"options": "Sales Invoice",
			"read_only": 1,
			"no_copy": 1,
			"module": "Vuna Transport",
		}
	)
	fields["Sales Order Item"] = [
		{
			"fieldname": "vuna_return_request_item",
			"fieldtype": "Data",
			"label": "Return Request Item",
			"read_only": 1,
			"no_copy": 1,
			"hidden": 1,
			"module": "Vuna Transport",
		}
	]
	create_custom_fields(fields, ignore_validate=True)


def ensure_item_transport_requirement():
	"""Install just this new field on upgrades; do not overwrite unrelated Item customizations."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	fixture = frappe.get_file_json(
		frappe.get_app_path("vuna_transport", "vuna_transport", "custom", "item.json")
	)
	field = next(row for row in fixture["custom_fields"] if row["fieldname"] == "vuna_requires_transport")
	# Exported record metadata is not part of the field definition. In particular,
	# an old `modified` value replaces the live timestamp and makes save() fail
	# Frappe's optimistic-lock check on an already-installed Custom Field.
	record_metadata = {"name", "creation", "modified", "modified_by", "owner", "docstatus", "doctype"}
	definition = {key: value for key, value in field.items() if key not in record_metadata}
	create_custom_fields({"Item": [definition]})


def ensure_transport_demand_sources():
	"""Initialize source policies before other setup helpers save the singleton.

	Keep configured rows intact and preserve legacy sales-generation choices.
	Returns and purchasing remain explicit opt-ins; new demand stays draft.
	"""
	settings = frappe.get_single("Transport Settings")
	if settings.get("demand_sources"):
		return
	settings.append(
		"demand_sources",
		{
			"source_document_type": "Sales Order",
			"enabled": 1,
			"creation_mode": "Automatic" if settings.get("auto_create_delivery_orders") else "Manual",
			"auto_submit_delivery_orders": settings.get("auto_submit_delivery_orders") or 0,
			"auto_submit_demand": 0,
		},
	)
	settings.append(
		"demand_sources",
		{
			"source_document_type": "Material Request",
			"enabled": 1,
			"creation_mode": "Manual",
			"auto_submit_demand": 0,
		},
	)
	settings.save(ignore_permissions=True)


def ensure_delivery_methods():
	"""Seed standard policies. Custom names never determine workflow behavior."""
	for name, buying, selling, internal, required, arranger in (
		("Company Delivery", 0, 1, 0, 1, "Company"),
		("Customer Pickup", 0, 1, 0, 0, "Counterparty"),
		("Company Collection", 1, 0, 0, 1, "Company"),
		("Supplier Delivery", 1, 0, 0, 0, "Counterparty"),
		("Internal Transfer", 0, 0, 1, 1, "Company"),
		("Return Collection", 0, 1, 1, 0, "Company"),
		("Customer Return Drop-off", 0, 1, 0, 0, "Counterparty"),
	):
		if not frappe.db.exists("Delivery Method", name):
			frappe.get_doc(
				{
					"doctype": "Delivery Method",
					"delivery_method_name": name,
					"buying": buying,
					"selling": selling,
					"internal": internal,
					"transport_arranged_by": arranger,
					"requires_transport_planning": required,
					"requires_vehicle_allocation": required,
					"requires_delivery_trip": required,
				}
			).insert(ignore_permissions=True)


def ensure_transport_uoms():
	"""Ensure transport defaults exist after ERPNext masters are initialized."""
	for uom_name in DEFAULT_TRANSPORT_UOMS.values():
		if not frappe.db.exists("UOM", uom_name):
			frappe.get_doc(
				{
					"doctype": "UOM",
					"uom_name": uom_name,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

	for fieldname, uom_name in DEFAULT_TRANSPORT_UOMS.items():
		if not frappe.db.get_single_value("Transport Settings", fieldname):
			frappe.db.set_single_value("Transport Settings", fieldname, uom_name)


def normalize_transport_cost_natures():
	"""Convert the retired Accessorial / Actual value to the supported Fixed nature."""
	for doctype, fieldname in (
		("Transport Cost Component", "default_cost_nature"),
		("Transport Cost Structure Component", "cost_nature"),
		("Transport Cost Structure Assignment Component", "cost_nature"),
	):
		if frappe.db.has_column(doctype, fieldname):
			table = frappe.qb.DocType(doctype)
			frappe.qb.update(table).set(table[fieldname], "Fixed").where(
				table[fieldname] == "Accessorial / Actual"
			).run()


def ensure_dispatch_scan_roles():
	"""Seed configurable dispatch-scan permissions without overwriting user changes."""
	if not frappe.db.exists("DocType", "Transport Settings") or not frappe.db.exists(
		"DocType", "Transport Scan Role"
	):
		return

	settings = frappe.get_single("Transport Settings")
	changed = False
	for fieldname, roles in DEFAULT_DISPATCH_SCAN_ROLES.items():
		configured_roles = {row.role for row in (getattr(settings, fieldname, None) or []) if row.role}
		if configured_roles and configured_roles != LEGACY_DEFAULT_DISPATCH_SCAN_ROLES[fieldname]:
			continue
		if configured_roles == LEGACY_DEFAULT_DISPATCH_SCAN_ROLES[fieldname]:
			settings.set(fieldname, [])
		for role in roles:
			if frappe.db.exists("Role", role):
				settings.append(fieldname, {"role": role})
				changed = True

	if changed:
		settings.save(ignore_permissions=True)


def migrate_province_to_territory():
	"""Move development-era Province links to ERPNext non-group Territories."""
	if frappe.db.has_column("Address", "vuna_province") and frappe.db.has_column("Address", "vuna_territory"):
		for row in frappe.db.sql(
			"""
			select name, vuna_province
			from `tabAddress`
			where ifnull(vuna_province, '') != '' and ifnull(vuna_territory, '') = ''
			""",
			as_dict=True,
		):
			territory = frappe.db.get_value("Territory", {"name": row.vuna_province, "is_group": 0}, "name")
			if territory:
				frappe.db.set_value("Address", row.name, "vuna_territory", territory, update_modified=False)

	if frappe.db.has_column("County", "province") and frappe.db.has_column("County", "territory"):
		for row in frappe.db.sql(
			"""
			select name, province
			from `tabCounty`
			where ifnull(province, '') != '' and ifnull(territory, '') = ''
			""",
			as_dict=True,
		):
			territory = frappe.db.get_value("Territory", {"name": row.province, "is_group": 0}, "name")
			if territory:
				frappe.db.set_value("County", row.name, "territory", territory, update_modified=False)

	if frappe.db.has_column("Transport Destination Rate", "province") and frappe.db.has_column(
		"Transport Destination Rate", "territory"
	):
		frappe.db.sql(
			"""
			update `tabTransport Destination Rate` r
			join `tabTerritory` t on t.name = r.province and t.is_group = 0
			set r.territory = t.name
			where ifnull(r.province, '') != '' and ifnull(r.territory, '') = ''
			"""
		)
