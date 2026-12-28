"""Vehicle custody in a shared Transit Warehouse, using ERPNext inventory dimensions.

An explicit Vehicle mapping or Transport Settings default opts into dimensioned stock. Historical
dedicated warehouses keep their untagged ledger until operators empty/migrate them.
"""

import frappe
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, get_datetime, now_datetime

WAREHOUSE_FIELD = "vuna_transit_warehouse"
DIMENSION = "Transport Vehicle"
FIELD = "vuna_stock_vehicle"
TARGET_FIELD = "to_vuna_stock_vehicle"
DEFAULT_FIELD = "default_transit_warehouse"


def ensure_vehicle_inventory():
	"""Idempotent schema setup only; never relabel or move existing stock."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Vehicle": [
				{
					"fieldname": WAREHOUSE_FIELD,
					"fieldtype": "Link",
					"options": "Warehouse",
					"label": "Transit Warehouse",
					"insert_after": "vuna_transport_cost_structure",
					"description": "Overrides the company's default Transit Warehouse; stock remains separated by vehicle.",
					"depends_on": "eval:doc.vuna_transport_enabled",
					"module": "Vuna Transport",
					"search_index": 1,
				}
			]
		}
	)
	if not frappe.db.exists("Inventory Dimension", DIMENSION):
		frappe.get_doc(
			{
				"doctype": "Inventory Dimension",
				"dimension_name": DIMENSION,
				"reference_document": "Vehicle",
				"source_fieldname": FIELD,
				"target_fieldname": FIELD,
				"apply_to_all_doctypes": 1,
				"validate_negative_stock": 1,
				"reqd": 0,
			}
		).insert(ignore_permissions=True)
	else:
		# Repair an interrupted schema setup without modifying the dimension policy.
		frappe.get_doc("Inventory Dimension", DIMENSION).add_custom_fields()
	frappe.db.add_index("Stock Ledger Entry", ["warehouse", FIELD], "vuna_vehicle_warehouse_idx")


def default_transit_warehouse(company=None):
	from vuna_transport.services.shared.company_transport_service import TRANSIT

	if frappe.get_meta("Company").has_field(TRANSIT):
		if not company:
			return None
		warehouse = frappe.get_cached_value("Company", company, TRANSIT)
		if warehouse and frappe.db.get_value("Warehouse", warehouse, "company") == company:
			return warehouse
		return None
	if not frappe.get_meta("Transport Settings").has_field(DEFAULT_FIELD):
		return None
	warehouse = frappe.db.get_single_value("Transport Settings", DEFAULT_FIELD, cache=False)
	if warehouse and (not company or frappe.db.get_value("Warehouse", warehouse, "company") == company):
		return warehouse
	return None


def legacy_warehouses(vehicle, company):
	if not frappe.get_meta("Warehouse").has_field("vehicle"):
		return []
	default = default_transit_warehouse(company)
	filters = {
		"vehicle": vehicle,
		"company": company,
		"warehouse_type": "Transit",
		"is_group": 0,
		"disabled": 0,
	}
	if default:
		filters["name"] = ["!=", default]
	return frappe.get_all(
		"Warehouse",
		filters=filters,
		pluck="name",
		limit_page_length=2,
	)


def mapped_warehouse(vehicle):
	"""Effective dimensioned warehouse; preserve existing dedicated assignments."""
	if not vehicle or not frappe.get_meta("Vehicle").has_field(WAREHOUSE_FIELD):
		return None
	values = frappe.db.get_value("Vehicle", vehicle, [WAREHOUSE_FIELD, "company"], as_dict=True)
	if not values:
		return None
	if values.get(WAREHOUSE_FIELD):
		return values.get(WAREHOUSE_FIELD)
	default = default_transit_warehouse(values.company)
	if default and not legacy_warehouses(vehicle, values.company):
		return default
	return None


def dimensioned_warehouse(warehouse):
	if not warehouse or not frappe.get_meta("Vehicle").has_field(WAREHOUSE_FIELD):
		return False
	if default_transit_warehouse(frappe.db.get_value("Warehouse", warehouse, "company")) == warehouse:
		return True
	if frappe.db.exists("Vehicle", {WAREHOUSE_FIELD: warehouse}):
		return True
	# Removing the final mapping must not turn a historically shared warehouse
	# back into pooled stock (e.g. after cancellation restores an old balance).
	return bool(
		frappe.get_meta("Stock Ledger Entry").has_field(FIELD)
		and frappe.db.exists("Stock Ledger Entry", {"warehouse": warehouse, FIELD: ["is", "set"]})
	)


def validate_default_warehouse(settings, fieldname=DEFAULT_FIELD):
	previous_getter = getattr(settings, "get_doc_before_save", None)
	previous = previous_getter() if callable(previous_getter) else None
	old = (previous.get(fieldname) if previous else None) or None
	warehouse = settings.get(fieldname) or None
	if old == warehouse:
		return  # Unrelated settings edits must not revalidate or move vehicle stock.
	if warehouse:
		values = frappe.db.get_value(
			"Warehouse", warehouse, ["company", "warehouse_type", "disabled", "is_group"], as_dict=True
		)
		if not values or values.warehouse_type != "Transit" or values.disabled or values.is_group:
			frappe.throw(_("Default Transit Warehouse must be an active, non-group Transit warehouse."))
		_require_dimension()
		if not dimensioned_warehouse(warehouse) and _has_stock(warehouse):
			frappe.throw(
				_(
					"Use an empty Default Transit Warehouse; existing untagged stock will not be assigned to vehicles automatically."
				)
			)
	if old:
		company = frappe.db.get_value("Warehouse", old, "company")
		vehicles = frappe.get_all(
			"Vehicle", filters={"company": company, WAREHOUSE_FIELD: ["is", "not set"]}, pluck="name"
		)
		# Vehicles with an override do not depend on the setting. A legacy
		# assignment likewise takes precedence, so do not block on its trip.
		vehicles = [name for name in vehicles if not legacy_warehouses(name, company)]
		if vehicles:
			sle = frappe.qb.DocType("Stock Ledger Entry")
			balances = (
				frappe.qb.from_(sle)
				.select(sle[FIELD], sle.item_code, Sum(sle.actual_qty).as_("qty"))
				.where((sle.warehouse == old) & sle[FIELD].isin(vehicles) & (sle.is_cancelled == 0))
				.groupby(sle[FIELD], sle.item_code)
				.run(as_dict=True)
			)
			if any(abs(flt(row.qty)) > 1e-6 for row in balances):
				frappe.throw(
					_(
						"Move the vehicles' remaining stock out of the current default warehouse before changing or clearing it."
					)
				)
			if frappe.get_all(
				"Delivery Trip",
				filters={"docstatus": 1, "status": ["not in", ["Completed", "Cancelled"]]},
				or_filters={"vehicle": ["in", vehicles], "vuna_current_vehicle": ["in", vehicles]},
				pluck="name",
				limit_page_length=1,
			):
				frappe.throw(_("Finish trips using the default warehouse before changing or clearing it."))


def _require_dimension():
	dimension = frappe.get_cached_doc("Inventory Dimension", DIMENSION)
	if (
		dimension.reference_document != "Vehicle"
		or dimension.source_fieldname != FIELD
		or dimension.target_fieldname != FIELD
		or not dimension.apply_to_all_doctypes
		or not dimension.validate_negative_stock
	):
		frappe.throw(
			_(
				"Restore the Transport Vehicle inventory dimension with all stock documents and negative-stock validation enabled."
			)
		)


def _validate_endpoint(vehicle, warehouse, company):
	if not vehicle or mapped_warehouse(vehicle) != warehouse:
		frappe.throw(_("Select a Vehicle whose Transit Warehouse is {0}.").format(warehouse))
	if frappe.db.get_value("Vehicle", vehicle, "company") != company:
		frappe.throw(_("The stock vehicle must belong to the document company."))
	_require_dimension()


def _has_stock(warehouse, vehicle=None):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(sle.item_code, Sum(sle.actual_qty).as_("qty"))
		.where((sle.warehouse == warehouse) & (sle.is_cancelled == 0))
	)
	if vehicle:
		query = query.where(sle[FIELD] == vehicle)
	return any(abs(flt(row.qty)) > 1e-6 for row in query.groupby(sle.item_code).run(as_dict=True))


def validate_vehicle_warehouse(doc, method=None):
	warehouse = doc.get(WAREHOUSE_FIELD)
	previous = doc.get_doc_before_save()
	old = previous.get(WAREHOUSE_FIELD) if previous else None
	old_company = (previous.get("company") if previous else None) or doc.company
	old_effective = old or (
		default_transit_warehouse(old_company)
		if previous and not legacy_warehouses(doc.name, old_company)
		else None
	)
	new_effective = warehouse or (
		default_transit_warehouse(doc.company)
		if previous and not legacy_warehouses(doc.name, doc.company)
		else None
	)
	if warehouse:
		values = frappe.db.get_value(
			"Warehouse", warehouse, ["company", "warehouse_type", "disabled", "is_group"], as_dict=True
		)
		if (
			not values
			or values.company != doc.company
			or values.warehouse_type != "Transit"
			or values.disabled
			or values.is_group
		):
			frappe.throw(
				_("Transit Warehouse must be an active, non-group Transit warehouse in the vehicle company.")
			)
		_require_dimension()
		if old != warehouse and not dimensioned_warehouse(warehouse) and _has_stock(warehouse):
			frappe.throw(
				_(
					"Use an empty Transit Warehouse when enabling shared vehicle stock. Existing untagged stock must be moved out first; it will not be assigned to a vehicle automatically."
				)
			)
	if previous and (old != warehouse or old_company != doc.company):
		if old_effective and old_effective != new_effective and _has_stock(old_effective, doc.name):
			frappe.throw(
				_(
					"Move this vehicle's remaining stock out of its old Transit Warehouse before changing the mapping."
				)
			)
		if (
			old_effective
			and old_effective != new_effective
			and frappe.get_all(
				"Delivery Trip",
				filters={"docstatus": 1, "status": ["not in", ["Completed", "Cancelled"]]},
				or_filters={"vuna_current_vehicle": doc.name, "vehicle": doc.name},
				pluck="name",
				limit_page_length=1,
			)
		):
			frappe.throw(_("Finish this vehicle's active trip before changing its Transit Warehouse."))
		if not old:
			legacy = (
				frappe.get_all(
					"Warehouse", filters={"company": doc.company, "vehicle": doc.name}, pluck="name"
				)
				if frappe.get_meta("Warehouse").has_field("vehicle")
				else []
			)
			if any(_has_stock(name) for name in legacy):
				frappe.throw(
					_(
						"Empty the existing dedicated vehicle warehouse before opting into dimensioned stock. Historical stock will not be relabelled automatically."
					)
				)


def _trip_vehicle(name):
	trip = frappe.get_doc("Delivery Trip", name)
	return trip.get("vuna_current_vehicle") or trip.vehicle


def _context_vehicle(doc):
	"""Derive custody from checked transport lineage, not a warehouse's pooled balance."""
	if doc.get("vuna_shipment_diversion"):
		from vuna_transport.services.execution.shipment_diversion_reallocation import execution_view

		diversion = frappe.get_doc("Shipment Diversion", doc.vuna_shipment_diversion)
		return diversion.vehicle if doc.get("is_return") else execution_view(diversion).vehicle
	for field in ("vuna_pickup_allocation", "vuna_vehicle_allocation"):
		if doc.get(field):
			return frappe.db.get_value("Vehicle Allocation", doc.get(field), "vehicle")
	if doc.get("vuna_supplier_purchase_receipt"):
		return _context_vehicle(frappe.get_doc("Purchase Receipt", doc.vuna_supplier_purchase_receipt))
	for field in ("vuna_transport_task", "vuna_pickup_task"):
		if doc.get(field):
			task = frappe.get_doc("Transport Trip Task", doc.get(field))
			return _trip_vehicle(task.delivery_trip)
	for field in ("vuna_return_pickup_proof", "vuna_unplanned_collection", "vuna_transport_proof"):
		if doc.get(field):
			proof = frappe.get_doc("Proof of Delivery", doc.get(field))
			return _trip_vehicle(proof.delivery_trip)
	if doc.get("vuna_return_request"):
		request = frappe.get_doc("Return Request", doc.vuna_return_request)
		if request.get("shipment_diversion"):
			from vuna_transport.services.execution.shipment_diversion_reallocation import execution_view

			return execution_view(frappe.get_doc("Shipment Diversion", request.shipment_diversion)).vehicle
		if request.get("delivery_trip"):
			return _trip_vehicle(request.delivery_trip)
	if doc.get("vuna_delivery_load"):
		allocation = frappe.db.get_value(
			"Transport Load", doc.vuna_delivery_load, "active_vehicle_allocation"
		)
		if allocation:
			return frappe.db.get_value("Vehicle Allocation", allocation, "vehicle")
	return None


def _posted_source_vehicle(doc, row):
	if doc.doctype == "Stock Entry" and row.get("ste_detail"):
		return frappe.db.get_value("Stock Entry Detail", row.ste_detail, TARGET_FIELD)
	if doc.doctype in ("Sales Invoice", "Delivery Note") and row.get("dn_detail") and doc.get("is_return"):
		return frappe.db.get_value("Delivery Note Item", row.dn_detail, FIELD)
	return None


def _set_endpoint(doc, row, field, warehouse, vehicle, authoritative, strict):
	if not dimensioned_warehouse(warehouse):
		# Standard mappers copy dimensions; goods leaving vehicle custody must lose its tag.
		row.set(field, None)
		return
	chosen = row.get(field)
	if authoritative and chosen and vehicle and chosen != vehicle:
		frappe.throw(
			_("Row {0}: Vehicle Stock must match the linked transport vehicle {1}.").format(row.idx, vehicle)
		)
	if not chosen and vehicle and mapped_warehouse(vehicle) == warehouse:
		chosen = vehicle
		row.set(field, chosen)
	if strict or chosen:
		_validate_endpoint(chosen, warehouse, doc.company)


def apply_vehicle_dimensions(doc, method=None, *, vehicle=None, strict=False):
	if doc.docstatus == 2 or not frappe.get_meta("Vehicle").has_field(WAREHOUSE_FIELD):
		return
	if doc.doctype in ("Sales Invoice", "Purchase Invoice", "POS Invoice") and not cint(
		doc.get("update_stock")
	):
		return
	rows = [*(doc.get("items") or []), *(doc.get("packed_items") or [])]
	shared = any(
		dimensioned_warehouse(row.get("s_warehouse") or row.get("warehouse"))
		or dimensioned_warehouse(row.get("t_warehouse"))
		or dimensioned_warehouse(row.get("rejected_warehouse"))
		for row in rows
	)
	if not shared and not any(
		row.get(FIELD) or row.get(TARGET_FIELD) or row.get("rejected_" + FIELD) for row in rows
	):
		return
	context = (vehicle or _context_vehicle(doc)) if shared else None
	authoritative = bool(context)
	context = context or doc.get("vehicle")
	for row in rows:
		if doc.doctype == "Stock Entry":
			source = _posted_source_vehicle(doc, row) or context
			_set_endpoint(
				doc, row, FIELD, row.get("s_warehouse"), source, bool(source) and authoritative, strict
			)
			_set_endpoint(doc, row, TARGET_FIELD, row.get("t_warehouse"), context, authoritative, strict)
		else:
			_set_endpoint(
				doc,
				row,
				FIELD,
				row.get("warehouse"),
				context or _posted_source_vehicle(doc, row),
				authoritative,
				strict,
			)
			if doc.doctype in ("Purchase Receipt", "Purchase Invoice"):
				_set_endpoint(
					doc,
					row,
					"rejected_" + FIELD,
					row.get("rejected_warehouse"),
					context,
					authoritative,
					strict,
				)


def vehicle_stock_balance(item_code, warehouse, vehicle, *, batch=None, serial=None, at=None):
	"""Sum ledger movements, not qty_after_transaction (which is warehouse-wide)."""
	_validate_endpoint(vehicle, warehouse, frappe.db.get_value("Warehouse", warehouse, "company"))
	sle = frappe.qb.DocType("Stock Ledger Entry")
	base = (
		(sle.item_code == item_code)
		& (sle.warehouse == warehouse)
		& (sle[FIELD] == vehicle)
		& (sle.is_cancelled == 0)
		& (sle.posting_datetime <= (at or now_datetime()))
	)
	if batch or serial:
		identity = frappe.qb.DocType("Serial and Batch Entry")
		query = (
			frappe.qb.from_(sle)
			.inner_join(identity)
			.on(identity.parent == sle.serial_and_batch_bundle)
			.select(Sum(identity.qty))
			.where(base & (sle.actual_qty != 0))
		)
		if batch:
			query = query.where(identity.batch_no == batch)
		if serial:
			query = query.where(identity.serial_no == serial)
		qty = flt(query.run()[0][0])
		legacy = (
			frappe.qb.from_(sle)
			.select(sle.actual_qty, sle.serial_no)
			.where(base & ((sle.serial_and_batch_bundle.isnull()) | (sle.serial_and_batch_bundle == "")))
		)
		if batch:
			legacy = legacy.where(sle.batch_no == batch)
		for row in legacy.run(as_dict=True):
			if serial:
				qty += (
					(1 if row.actual_qty > 0 else -1) if serial in get_serial_nos(row.serial_no or "") else 0
				)
			else:
				qty += flt(row.actual_qty)
		return qty
	return flt(frappe.qb.from_(sle).select(Sum(sle.actual_qty)).where(base).run()[0][0])


def validate_stock_document(doc, method=None):
	apply_vehicle_dimensions(doc, strict=True)


def validate_vehicle_ledger(sle, method=None):
	"""Final backstop for every stock voucher, including manual entries and reconciliation."""
	if cint(sle.get("is_cancelled")) or not flt(sle.actual_qty) or not dimensioned_warehouse(sle.warehouse):
		return
	_validate_endpoint(sle.get(FIELD), sle.warehouse, sle.company)
	if flt(sle.actual_qty) >= 0:
		return
	from vuna_transport.services.execution.transfer_proof_service import stock_identities

	row = frappe._dict(sle.as_dict())
	row.transfer_qty = abs(flt(sle.actual_qty))
	at = get_datetime(f"{sle.posting_date} {sle.posting_time or '00:00:00'}")
	for batch, identity in stock_identities(row).items():
		if vehicle_stock_balance(
			sle.item_code, sle.warehouse, sle.get(FIELD), batch=batch or None, at=at
		) + 1e-6 < abs(flt(identity["stock_qty"])):
			frappe.throw(
				_("Insufficient stock for Vehicle {0}, Item {1}, Batch {2} in {3}.").format(
					sle.get(FIELD), sle.item_code, batch or "", sle.warehouse
				)
			)
		for serial in identity["serials"]:
			if (
				vehicle_stock_balance(sle.item_code, sle.warehouse, sle.get(FIELD), serial=serial, at=at)
				< 1 - 1e-6
			):
				frappe.throw(_("Serial {0} is not held by Vehicle {1}.").format(serial, sle.get(FIELD)))


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_warehouse_vehicles(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None = None,
	as_dict: bool = False,
):
	"""Permission-aware Link search for overrides and inherited default assignments."""
	from vuna_transport.services.shared.security_service import (
		require_doctype_permission,
		require_document_permission,
	)

	require_doctype_permission("Vehicle", "read")
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	warehouse_name = filters.get("warehouse")
	if not warehouse_name:
		return []
	warehouse = frappe.get_doc("Warehouse", warehouse_name)
	require_document_permission(warehouse, "read")
	if warehouse.is_group or warehouse.disabled or warehouse.warehouse_type != "Transit":
		return []
	vehicle = frappe.qb.DocType("Vehicle")
	condition = vehicle[WAREHOUSE_FIELD] == warehouse_name
	if default_transit_warehouse(warehouse.company) == warehouse_name:
		unassigned = vehicle[WAREHOUSE_FIELD].isnull() | (vehicle[WAREHOUSE_FIELD] == "")
		if frappe.get_meta("Warehouse").has_field("vehicle"):
			legacy = frappe.qb.DocType("Warehouse")
			names = (
				frappe.qb.from_(legacy)
				.select(legacy.vehicle)
				.where(
					(legacy.company == warehouse.company)
					& (legacy.warehouse_type == "Transit")
					& (legacy.is_group == 0)
					& (legacy.disabled == 0)
					& (legacy.name != warehouse_name)
					& legacy.vehicle.isnotnull()
					& (legacy.vehicle != "")
				)
			)
			unassigned &= vehicle.name.notin(names)
		condition |= unassigned
	candidates = (
		frappe.qb.from_(vehicle)
		.select(vehicle.name)
		.where((vehicle.company == warehouse.company) & condition & vehicle.name.like(f"%{txt}%"))
		.run(pluck=True)
	)
	if not candidates:
		return []
	return frappe.get_list(
		"Vehicle",
		filters={"name": ["in", candidates], "company": warehouse.company},
		fields=["name", "model"],
		order_by="name",
		start=cint(start),
		page_length=min(max(cint(page_len), 1), 100),
		as_list=not as_dict,
	)
