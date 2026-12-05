"""Validation and master-data synchronization for ERPNext Vehicles."""

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime
from pypika.terms import ExistsCriterion

from vuna_transport.services.fleet.license_plate_service import normalize_and_validate_license_plate
from vuna_transport.services.fleet.vehicle_availability_service import (
	get_vehicle_availability_map,
	get_vehicle_status,
)
from vuna_transport.services.fleet.vehicle_owner_service import normalize_vehicle_owner
from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)


def validate_vehicle(doc, method=None):
	"""Populate standard Vehicle fields from the selected Vuna Vehicle Model."""
	_normalize_and_validate_vehicle_license_plate(doc)
	_normalize_vehicle_owner_fields(doc)
	_validate_vehicle_operational_roles(doc)
	_validate_vehicle_asset(doc)
	_validate_vehicle_cost_structure(doc)
	if not getattr(doc, "vuna_vehicle_model", None):
		category_name = getattr(doc, "vuna_vehicle_category", None)
		if category_name:
			category = frappe.get_cached_doc("Vehicle Category", category_name)
			if getattr(category, "vehicle_model", None):
				doc.vuna_vehicle_model = category.vehicle_model
				return validate_vehicle(doc, method)
		return

	vehicle_model = frappe.get_cached_doc("Vehicle Model", doc.vuna_vehicle_model)
	if vehicle_model.disabled:
		frappe.throw(_("Vehicle Model {0} is disabled.").format(vehicle_model.name))

	doc.make = vehicle_model.manufacturer
	doc.model = vehicle_model.model_name
	if vehicle_model.fuel_type and vehicle_model.fuel_type in (
		"Petrol",
		"Diesel",
		"Natural Gas",
		"Electric",
	):
		doc.fuel_type = vehicle_model.fuel_type


def _normalize_and_validate_vehicle_license_plate(doc):
	"""Keep transport Vehicle registration marks in one searchable canonical form."""
	if not getattr(doc, "vuna_transport_enabled", 0) or not getattr(doc, "license_plate", None):
		return
	doc.license_plate = normalize_and_validate_license_plate(
		doc.license_plate, getattr(doc, "vuna_vehicle_category", None)
	)


def _normalize_vehicle_owner_fields(doc):
	"""Remove owner-specific values that no longer apply after an owner change."""
	if normalize_vehicle_owner(getattr(doc, "vuna_vehicle_owner", None)) == "Company":
		doc.vuna_supplier = None


def _validate_vehicle_operational_roles(doc):
	"""Validate role assignments without coupling roles to availability or permissions."""
	roles = (
		doc.get("vuna_operational_roles")
		if hasattr(doc, "get")
		else getattr(doc, "vuna_operational_roles", None)
	)
	role_names = [
		getattr(row, "operational_role", None)
		for row in (roles or [])
		if getattr(row, "operational_role", None)
	]
	duplicates = sorted({role for role in role_names if role_names.count(role) > 1})
	if duplicates:
		frappe.throw(
			_("Vehicle Classifications cannot contain duplicates: {0}.").format(", ".join(duplicates))
		)
	if not role_names:
		return
	disabled_roles = frappe.get_all(
		"Vehicle Classification",
		filters={"name": ["in", role_names], "disabled": 1},
		pluck="name",
	)
	if disabled_roles:
		frappe.throw(
			_("Disabled Vehicle Classifications cannot be assigned: {0}.").format(", ".join(disabled_roles))
		)


def get_vehicles_by_operational_role(role, *, company=None, include_disabled=False):
	"""Return Vehicles assigned to a role, without changing other fleet rules."""
	if not role:
		return []
	role_rows = frappe.get_all(
		"Vehicle Classification Item",
		filters={"operational_role": role},
		pluck="parent",
	)
	if not role_rows:
		return []
	vehicle_filters = {"name": ["in", role_rows]}
	if company:
		vehicle_filters["company"] = company
	if not include_disabled:
		vehicle_filters["docstatus"] = ["<", 2]
	return frappe.get_all("Vehicle", filters=vehicle_filters, pluck="name")


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_unlinked_assets(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None = None
):
	"""Return submitted, usable Assets not already linked to another Vehicle."""
	require_doctype_permission("Asset", "read")
	filters = frappe.parse_json(filters or {})
	company = filters.get("company")
	current_vehicle = filters.get("current_vehicle") or ""
	searchfield = searchfield if searchfield in ("name", "asset_name") else "name"
	asset = frappe.qb.DocType("Asset")
	vehicle = frappe.qb.DocType("Vehicle")
	linked_vehicle = (
		frappe.qb.from_(vehicle)
		.select(vehicle.name)
		.where((vehicle.vuna_asset == asset.name) & (vehicle.name != current_vehicle))
	)
	query = (
		frappe.qb.from_(asset)
		.select(asset.name, asset.asset_name, asset.company)
		.where((asset.docstatus == 1) & asset.status.notin(["Sold", "Scrapped", "Cancelled"]))
		.where(ExistsCriterion(linked_vehicle).negate())
		.orderby(asset.asset_name, asset.name)
		.limit(page_len)
		.offset(start)
	)
	if company:
		query = query.where(asset.company == company)
	if txt:
		query = query.where(asset[searchfield].like(f"%{txt}%"))
	rows = query.run()
	if not rows:
		return []
	readable = set(
		frappe.get_list(
			"Asset", filters={"name": ["in", [row[0] for row in rows]]}, pluck="name", limit=len(rows)
		)
	)
	return [row for row in rows if row[0] in readable]


def _validate_vehicle_asset(doc):
	asset_name = getattr(doc, "vuna_asset", None)
	if not asset_name:
		if (
			getattr(doc, "vuna_transport_enabled", 0)
			and normalize_vehicle_owner(getattr(doc, "vuna_vehicle_owner", None)) == "Company"
		):
			frappe.throw(_("A company-owned transport Vehicle must have a linked Asset."))
		return
	asset = frappe.get_cached_doc("Asset", asset_name)
	if not doc.company and asset.company:
		doc.company = asset.company
	if doc.company and asset.company and doc.company != asset.company:
		frappe.throw(
			_("Vehicle company {0} must match Asset {1} company {2}.").format(
				doc.company, asset.name, asset.company
			)
		)
	duplicate = frappe.db.get_value(
		"Vehicle",
		{
			"name": ["!=", doc.name or ""],
			"vuna_asset": asset.name,
		},
		"name",
	)
	if duplicate:
		frappe.throw(_("Asset {0} is already linked to Vehicle {1}.").format(asset.name, duplicate))


def _validate_vehicle_cost_structure(doc):
	"""Ensure the selected submitted cost structure matches this Vehicle's owner."""
	structure_name = getattr(doc, "vuna_transport_cost_structure", None)
	if not structure_name:
		return

	structure = frappe.db.get_value(
		"Transport Cost Structure",
		structure_name,
		["company", "vehicle_owner", "disabled", "docstatus"],
		as_dict=True,
	)
	if not structure:
		frappe.throw(_("Transport Cost Structure {0} was not found.").format(structure_name))
	if structure.docstatus != 1:
		frappe.throw(_("Transport Cost Structure {0} must be submitted.").format(structure_name))
	if structure.disabled:
		previous_getter = getattr(doc, "get_doc_before_save", None)
		previous = previous_getter() if callable(previous_getter) else None
		unchanged = previous and all(
			getattr(previous, field, None) == getattr(doc, field, None)
			for field in ("vuna_transport_cost_structure", "company", "vuna_vehicle_owner")
		)
		if not unchanged:
			frappe.throw(
				_("Disabled Transport Cost Structure {0} cannot be assigned.").format(structure_name)
			)
	if structure.company and doc.company and structure.company != doc.company:
		frappe.throw(
			_("Transport Cost Structure {0} belongs to Company {1}.").format(
				structure_name, structure.company
			)
		)
	vehicle_owner = normalize_vehicle_owner(getattr(doc, "vuna_vehicle_owner", None))
	structure_owner = normalize_vehicle_owner(structure.vehicle_owner)
	if structure_owner and vehicle_owner and structure_owner != vehicle_owner:
		frappe.throw(
			_(
				"Transport Cost Structure {0} is for {1}-owned Vehicles, but this Vehicle is {2}-owned."
			).format(structure_name, structure_owner, vehicle_owner)
		)


@frappe.whitelist()
def get_vehicle_operational_status(vehicle: str):
	"""Return the current derived status for one readable standard Vehicle."""
	doc = frappe.get_doc("Vehicle", vehicle)
	require_document_permission(doc, "read")
	result = get_vehicle_status(doc.name)
	result.evaluated_at = now_datetime()
	return result


def sync_vehicle_operational_snapshots(vehicle_names=None):
	"""Refresh filterable Vehicle status snapshots using one bulk evaluation."""
	if not frappe.db.table_exists("Vehicle"):
		return
	meta = frappe.get_meta("Vehicle")
	if not meta.has_field("vuna_operational_status"):
		return

	vehicle_names = list(dict.fromkeys(vehicle_names or []))
	if not vehicle_names:
		vehicle_names = frappe.get_all("Vehicle", pluck="name")
	if not vehicle_names:
		return

	evaluated_at = now_datetime()
	results = get_vehicle_availability_map(
		vehicle_names=vehicle_names,
		from_time=evaluated_at,
		to_time=add_to_date(evaluated_at, seconds=1),
	)
	for vehicle_name, result in results.items():
		frappe.db.set_value(
			"Vehicle",
			vehicle_name,
			{
				"vuna_operational_status": result.operational_state,
				"vuna_dispatch_eligible": cint(result.dispatch_eligible),
				"vuna_status_updated_at": evaluated_at,
			},
			update_modified=False,
		)
	return results


def sync_related_vehicle_snapshots(doc, method=None):
	"""Resolve Vehicles affected by an authoritative operational record."""
	vehicle_names = set()
	doctype = doc.doctype
	if doctype == "Vehicle":
		vehicle_names.add(doc.name)
	elif doctype in (
		"Vehicle Document",
		"Vehicle Availability Block",
		"Vehicle Incident",
	):
		_add_name(vehicle_names, getattr(doc, "vehicle", None))
	elif doctype == "Vehicle Allocation":
		_add_name(vehicle_names, getattr(doc, "vehicle", None))
		if getattr(doc, "replacement_of", None):
			_add_name(
				vehicle_names,
				frappe.db.get_value("Vehicle Allocation", doc.replacement_of, "vehicle"),
			)
	elif doctype == "Delivery Trip":
		_add_name(vehicle_names, getattr(doc, "vuna_current_vehicle", None))
		_add_name(vehicle_names, getattr(doc, "vehicle", None))
		before = doc.get_doc_before_save()
		if before:
			_add_name(vehicle_names, getattr(before, "vuna_current_vehicle", None))
			_add_name(vehicle_names, getattr(before, "vehicle", None))
	elif doctype in ("Asset", "Asset Repair"):
		asset = doc.name if doctype == "Asset" else getattr(doc, "asset", None)
		vehicle_names.update(_vehicles_for_asset(asset))
	elif doctype == "Asset Maintenance Log":
		maintenance = getattr(doc, "asset_maintenance", None)
		asset = frappe.db.get_value("Asset Maintenance", maintenance, "asset_name")
		vehicle_names.update(_vehicles_for_asset(asset))
	elif doctype == "Transport Load":
		from vuna_transport.services.fleet.vehicle_allocation_service import get_allocation_names_for_load

		allocation_names = get_allocation_names_for_load(doc.name)
		if allocation_names:
			vehicle_names.update(
				frappe.get_all(
					"Vehicle Allocation",
					filters={"name": ["in", allocation_names], "vehicle": ["is", "set"]},
					pluck="vehicle",
				)
			)

	if vehicle_names:
		sync_vehicle_operational_snapshots(sorted(vehicle_names))


def _vehicles_for_asset(asset):
	if not asset:
		return []
	return frappe.get_all("Vehicle", filters={"vuna_asset": asset}, pluck="name")


def _add_name(names, value):
	if value:
		names.add(value)
