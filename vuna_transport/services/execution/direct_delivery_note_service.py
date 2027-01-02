"""Explicitly reconcile Sales Order Delivery Notes with reserved transport work."""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import escape_html, flt, get_link_to_form

from vuna_transport.services.execution.dispatch_guard_service import (
	CLOSED_LOAD_STATUSES,
	get_locked_delivery_load,
	validate_load_is_operational,
)
from vuna_transport.services.shared.security_service import require_document_permission

EPSILON = 1e-6


def _draft_note(name, lock=False):
	note = frappe.get_doc("Delivery Note", name, for_update=lock)
	require_document_permission(note, "write")
	if note.docstatus != 0 or note.is_return or note.get("vuna_shipment_diversion"):
		frappe.throw(_("Select a saved, draft customer Delivery Note without a shipment diversion."))
	if note.get("vuna_delivery_load"):
		frappe.throw(_("This Delivery Note is already linked to a Transport Load."))
	return note


def _lock_sales_orders(note):
	for name in sorted({row.against_sales_order for row in note.items if row.against_sales_order}):
		frappe.db.get_value("Sales Order", name, "name", for_update=True)


def _sales_items(note, lock=False):
	"""Exact source rows, not item-code matches across orders or companies."""
	result = {}
	if lock:
		_lock_sales_orders(note)
	for name in sorted({row.against_sales_order for row in note.items if row.against_sales_order}):
		order = frappe.get_doc("Sales Order", name)
		require_document_permission(order, "read")
		if order.docstatus != 1 or order.company != note.company or order.customer != note.customer:
			frappe.throw(
				_("Delivery Note Sales Orders must be submitted and match its company and customer.")
			)
		for item in order.items:
			result[item.name] = (order.name, item)
	for row in note.items:
		if not row.against_sales_order:
			continue
		match = result.get(row.so_detail)
		if not match or match[0] != row.against_sales_order or match[1].item_code != row.item_code:
			frappe.throw(
				_("Row {0}: select the exact Sales Order item for {1}.").format(row.idx, row.item_code)
			)
	return {row.so_detail: result[row.so_detail] for row in note.items if row.against_sales_order}


def _demand_items(source_items, company):
	if not source_items:
		return []
	item, demand = frappe.qb.DocType("Transport Demand Item"), frappe.qb.DocType("Transport Demand")
	return (
		frappe.qb.from_(item)
		.join(demand)
		.on(item.parent == demand.name)
		.select(item.name, item.source_item, item.parent)
		.where(
			(item.parenttype == "Transport Demand")
			& item.source_item.isin(list(source_items))
			& (demand.company == company)
			& (demand.docstatus == 1)
			& (demand.movement_type == "Customer Delivery")
			& (demand.source_document_type == "Sales Order")
			& (demand.migration_archived == 0)
		)
		.run(as_dict=True)
	)


def _reservation_balances(source_items, company):
	from vuna_transport.services.planning.customer_demand_load_service import posted_sales_quantities
	from vuna_transport.services.planning.transport_load_service import get_committed_quantities

	items = _demand_items(source_items, company)
	names = [row.name for row in items]
	committed = get_committed_quantities(names)
	posted = posted_sales_quantities(names)
	balances = defaultdict(float)
	for row in items:
		balances[row.source_item] += max(flt(committed.get(row.name)) - flt(posted.get(row.name)), 0)
	return balances, items


def _blocking_loads(demand_items, company):
	if not demand_items or not frappe.has_permission("Transport Load", "read"):
		return []
	rows = frappe.get_all(
		"Transport Load Item",
		filters={"transport_demand_item": ["in", demand_items], "parenttype": "Transport Load"},
		pluck="parent",
	)
	return (
		frappe.get_list(
			"Transport Load",
			filters={"name": ["in", rows], "company": company, "docstatus": ["in", [0, 1]]},
			pluck="name",
			limit_page_length=100,
		)
		if rows
		else []
	)


def validate_unlinked_submission(doc, method=None):
	"""Run before ERPNext changes delivered_qty or posts stock; never release loads."""
	if (
		doc.is_return
		or doc.get("vuna_delivery_load")
		or doc.get("vuna_shipment_diversion")
		or not any(row.against_sales_order for row in doc.items)
	):
		return
	if any(row.get("vuna_delivery_load_order") for row in doc.items):
		frappe.throw(
			_("Delivery Note item transport links require a header Transport Load. Use Link Transport Load.")
		)
	# Serialize against new planning reservations, but leave ordinary unreserved
	# deliveries entirely to ERPNext's existing source and quantity validation.
	_lock_sales_orders(doc)
	references = {row.so_detail for row in doc.items if row.against_sales_order and row.so_detail}
	balances, demand_items = _reservation_balances(references, doc.company)
	from vuna_transport.services.execution.shipment_diversion_order_service import pending_diversion_stock

	diverted = pending_diversion_stock(list(references))
	if not any(flt(balances.get(key)) + flt(diverted.get(key)) > EPSILON for key in references):
		return
	sources = _sales_items(doc)
	requested = defaultdict(float)
	for row in doc.items:
		if not row.against_sales_order:
			continue
		stock = flt(row.qty) * flt(row.conversion_factor)
		if not math.isfinite(stock) or stock <= 0 or flt(row.conversion_factor) <= 0:
			frappe.throw(
				_("Row {0}: delivery quantities and UOM conversions must be positive and finite.").format(
					row.idx
				)
			)
		requested[row.so_detail] += stock
	for key, stock in requested.items():
		item = sources[key][1]
		reserved = flt(balances.get(key)) + flt(diverted.get(key))
		if reserved <= EPSILON:
			continue
		remaining = max(flt(item.qty) - flt(item.delivered_qty), 0) * flt(item.conversion_factor)
		available = max(remaining - reserved, 0)
		if stock <= available + EPSILON:
			continue
		loads = _blocking_loads([row.name for row in demand_items if row.source_item == key], doc.company)
		frappe.throw(
			_(
				"Item {0}: this Delivery Note needs {1} {2}, but only {3} {2} is unreserved. "
				"Transport work already reserves the remaining quantity ({4}). "
				"Use Link Transport Load on this draft Delivery Note, or open the existing allocation-generated draft. "
				"If these goods will not use that allocation, use Defer Items to release only the affected quantities. "
				"Do not cancel all Transport Loads."
			).format(
				escape_html(item.item_code),
				stock,
				escape_html(item.stock_uom),
				available,
				", ".join(get_link_to_form("Transport Load", name) for name in loads)
				or _("ask your transport planner"),
			),
			title=_("Link Reserved Transport Quantities"),
		)


def _candidate_rows(note, sources):
	demand_items = _demand_items(sources, note.company)
	if not demand_items:
		return []
	item, load = frappe.qb.DocType("Transport Load Item"), frappe.qb.DocType("Transport Load")
	di = frappe.qb.DocType("Transport Demand Item")
	rows = (
		frappe.qb.from_(item)
		.join(load)
		.on(item.parent == load.name)
		.join(di)
		.on(item.transport_demand_item == di.name)
		.select(
			item.name,
			item.parent,
			item.transport_demand,
			item.item_code,
			item.uom,
			item.stock_uom,
			item.conversion_factor,
			item.allocated_quantity,
			item.delivery_address,
			load.source_warehouse,
			di.source_item,
		)
		.where(
			item.transport_demand_item.isin([row.name for row in demand_items])
			& (item.parenttype == "Transport Load")
			& (load.company == note.company)
			& (load.docstatus == 1)
			& load.status.notin([*CLOSED_LOAD_STATUSES, "Dispatched", "Exception Resolution"])
		)
		.orderby(item.parent)
		.orderby(item.idx)
		.run(as_dict=True)
	)
	readable = (
		set(
			frappe.get_list(
				"Transport Load",
				filters={"name": ["in", list({r.parent for r in rows})]},
				pluck="name",
				limit_page_length=100,
			)
		)
		if rows
		else set()
	)
	readable_demands = (
		set(
			frappe.get_list(
				"Transport Demand",
				filters={"name": ["in", list({r.transport_demand for r in rows})]},
				pluck="name",
				limit_page_length=100,
			)
		)
		if rows
		else set()
	)
	return [row for row in rows if row.parent in readable and row.transport_demand in readable_demands]


def _other_notes(rows, current):
	if not rows:
		return []
	item, note = frappe.qb.DocType("Delivery Note Item"), frappe.qb.DocType("Delivery Note")
	return (
		frappe.qb.from_(item)
		.join(note)
		.on(item.parent == note.name)
		.select(item.vuna_delivery_load_order, item.qty, note.name, note.docstatus)
		.where(
			item.vuna_delivery_load_order.isin([row.name for row in rows])
			& (item.parenttype == "Delivery Note")
			& (note.docstatus != 2)
			& (note.is_return == 0)
			& (note.name != current)
		)
		.run(as_dict=True)
	)


def match_rows(note, rows, used):
	"""One chosen load must cover the whole note, using exact rows and transaction UOM."""
	mapping, current = [], defaultdict(float)
	for item in note.items:
		matches = [
			row
			for row in rows
			if row.source_item == item.so_detail
			and row.item_code == item.item_code
			and row.uom == item.uom
			and row.stock_uom == item.stock_uom
			and math.isfinite(flt(item.conversion_factor))
			and flt(item.conversion_factor) > 0
			and abs(flt(row.conversion_factor) - flt(item.conversion_factor)) <= 1e-9
			and row.delivery_address == note.shipping_address_name
			and (not row.source_warehouse or row.source_warehouse == item.warehouse)
		]
		if len(matches) != 1 or not math.isfinite(flt(item.qty)) or flt(item.qty) <= 0:
			return None
		row = matches[0]
		current[row.name] += flt(item.qty)
		available = max(flt(row.allocated_quantity) - flt(used.get(row.name)), 0)
		if current[row.name] > available + EPSILON:
			return None
		mapping.append(
			{
				"delivery_note_item": item.name,
				"load_item": row.name,
				"row_no": item.idx,
				"sales_order": item.against_sales_order,
				"item_code": item.item_code,
				"quantity": item.qty,
				"uom": item.uom,
				"available_quantity": available,
			}
		)
	return mapping


def _options(note):
	sources = _sales_items(note)
	rows = _candidate_rows(note, sources)
	other = _other_notes(rows, note.name)
	used = defaultdict(float)
	for row in other:
		used[row.vuna_delivery_load_order] += max(flt(row.qty), 0)
	grouped = defaultdict(list)
	for row in rows:
		grouped[row.parent].append(row)
	loads = []
	for name, items in grouped.items():
		mapping = match_rows(note, items, used)
		if mapping:
			loads.append({"name": name, "rows": mapping})
	drafts = list({row.name for row in other if row.docstatus == 0})
	visible_drafts = (
		frappe.get_list(
			"Delivery Note", filters={"name": ["in", drafts]}, pluck="name", limit_page_length=100
		)
		if drafts
		else []
	)
	return {"loads": loads, "existing_drafts": visible_drafts, "modified": str(note.modified)}


@frappe.whitelist()
def get_link_options(delivery_note: str) -> dict:
	return _options(_draft_note(delivery_note))


@frappe.whitelist(methods=["POST"])
def link_transport_load(
	delivery_note: str, transport_load: str, modified: str, mapping: list[dict] | str
) -> str:
	note = _draft_note(delivery_note)
	_sales_items(note, lock=True)
	load = get_locked_delivery_load(transport_load)
	require_document_permission(load, "read")
	validate_load_is_operational(load, _("linking a Delivery Note"))
	if load.company != note.company or load.status in ("Dispatched", "Exception Resolution"):
		frappe.throw(_("Select an undispatched Transport Load in the Delivery Note company."))
	note = _draft_note(delivery_note, lock=True)
	if str(note.modified) != modified:
		frappe.throw(_("This Delivery Note changed. Reload it and review the load matches again."))
	options = _options(note)
	chosen = next((row for row in options["loads"] if row["name"] == transport_load), None)
	parsed = frappe.parse_json(mapping) if isinstance(mapping, str) else mapping
	expected = {row["delivery_note_item"]: row["load_item"] for row in chosen["rows"]} if chosen else {}
	if (
		not chosen
		or not isinstance(parsed, list)
		or len(parsed) != len(expected)
		or any(
			not isinstance(row, dict)
			or not row.get("delivery_note_item")
			or not row.get("load_item")
			or expected.get(row.get("delivery_note_item")) != row.get("load_item")
			for row in parsed
		)
		or len({row.get("delivery_note_item") for row in parsed}) != len(expected)
	):
		frappe.throw(
			_(
				"The selected load no longer covers these exact items and quantities. Review existing drafts or reload the matches."
			)
		)
	from vuna_transport.services.fleet.vehicle_allocation_service import get_active_allocation
	from vuna_transport.services.integrations.erpnext_integration import (
		_set_delivery_note_transporter_info,
		_validate_delivery_note_allocation,
		_validate_delivery_orders_for_execution,
	)
	from vuna_transport.services.planning.load_validation_service import validate_load_allocations

	validate_load_allocations(load, for_execution=True)
	_validate_delivery_orders_for_execution(load)
	_validate_delivery_note_allocation(load)
	if load.get("pick_list") and frappe.db.get_value("Pick List", load.pick_list, "docstatus") == 0:
		frappe.throw(_("Submit or cancel the draft Pick List before linking this Delivery Note."))
	note.vuna_delivery_load = load.name
	note.vuna_delivery_order = None
	note.vuna_transport_demand = None
	for row in note.items:
		row.vuna_delivery_load_order = expected[row.name]
	allocation = get_active_allocation(load)
	if allocation:
		require_document_permission(allocation, "read")
	_set_delivery_note_transporter_info(note, allocation)
	note.save()
	note.add_comment(
		"Info",
		_("Linked to Transport Load {0} after reviewing exact Sales Order item matches.").format(
			get_link_to_form("Transport Load", load.name)
		),
	)
	return note.name
