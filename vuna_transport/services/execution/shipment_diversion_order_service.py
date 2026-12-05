"""Fulfil existing customer orders without adopting or rewriting those orders."""

import math
from collections import defaultdict

import frappe
from erpnext.controllers.status_updater import get_allowance_for
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from vuna_transport.services.shared.security_service import require_document_permission


def pending_diversion_stock(item_names, exclude_diversion=None):
	"""Only unposted quantities reserve the order; submitted notes already reduce its balance."""
	if not item_names:
		return {}
	d, i = frappe.qb.DocType("Shipment Diversion"), frappe.qb.DocType("Shipment Diversion Item")
	rows = (
		frappe.qb.from_(i)
		.join(d)
		.on(d.name == i.parent)
		.select(i.name, i.sales_order_item, i.stock_qty)
		.where(
			(d.docstatus == 1)
			& (d.use_existing_sales_order == 1)
			& (d.name != (exclude_diversion or ""))
			& i.sales_order_item.isin(item_names)
		)
	).run(as_dict=True)
	if not rows:
		return {}
	n, ni = frappe.qb.DocType("Delivery Note"), frappe.qb.DocType("Delivery Note Item")
	posted = dict(
		(
			frappe.qb.from_(ni)
			.join(n)
			.on(n.name == ni.parent)
			.select(ni.vuna_diversion_item, Sum(ni.stock_qty))
			.where(
				(n.docstatus == 1) & (n.is_return == 0) & ni.vuna_diversion_item.isin([r.name for r in rows])
			)
			.groupby(ni.vuna_diversion_item)
		).run()
	)
	result = defaultdict(float)
	for row in rows:
		result[row.sales_order_item] += max(flt(row.stock_qty) - flt(posted.get(row.name)), 0)
	return dict(result)


def pending_load_stock(item_names, exclude_load=None):
	"""Count pending load commitments, not quantities already delivered by those loads."""
	if not item_names:
		return {}
	l, li = frappe.qb.DocType("Transport Load"), frappe.qb.DocType("Transport Load Item")
	excluded = [exclude_load] if isinstance(exclude_load, str) else list(exclude_load or [])
	rows = []
	for source, link in (
		("Transport Demand Item", "transport_demand_item"),
		("Delivery Order Item", "delivery_order_item"),
	):
		if source == "Delivery Order Item" and not frappe.db.table_exists(source):
			continue
		i = frappe.qb.DocType(source)
		query = (
			frappe.qb.from_(li)
			.join(l)
			.on(l.name == li.parent)
			.join(i)
			.on(i.name == li[link])
			.select(li.name, i.sales_order_item, li.allocated_quantity, i.conversion_factor)
			.where(
				l.docstatus.isin([0, 1])
				& l.name.notin(excluded or [""])
				& i.sales_order_item.isin(item_names)
			)
		)
		if source == "Delivery Order Item":
			query = query.where(li.transport_demand_item.isnull() | (li.transport_demand_item == ""))
		rows.extend(query.run(as_dict=True))
	if not rows:
		return {}
	n, ni = frappe.qb.DocType("Delivery Note"), frappe.qb.DocType("Delivery Note Item")
	posted = dict(
		(
			frappe.qb.from_(ni)
			.join(n)
			.on(n.name == ni.parent)
			.select(ni.vuna_delivery_load_order, Sum(ni.stock_qty))
			.where(
				(n.docstatus == 1)
				& (n.is_return == 0)
				& ni.vuna_delivery_load_order.isin([r.name for r in rows])
			)
			.groupby(ni.vuna_delivery_load_order)
		).run()
	)
	result = defaultdict(float)
	for row in rows:
		result[row.sales_order_item] += max(
			flt(row.allocated_quantity) * flt(row.conversion_factor) - flt(posted.get(row.name)), 0
		)
	return dict(result)


def order_stock_limits(order):
	"""Use ERPNext's item override / Stock Settings fallback, in stock UOM."""
	item_allowances, global_qty, global_amount = {}, None, None
	limits = {}
	for row in order.items:
		allowance, item_allowances, global_qty, global_amount = get_allowance_for(
			row.item_code, item_allowances, global_qty, global_amount
		)
		ordered_stock = flt(row.qty) * flt(row.conversion_factor)
		limits[row.name] = ordered_stock + ordered_stock * flt(allowance) / 100
	return limits


def order_capacity(order, exclude_diversion=None, exclude_note=None, exclude_load=None):
	names = [row.name for row in order.items]
	limits = order_stock_limits(order)
	reserved = pending_diversion_stock(names, exclude_diversion)
	loads = pending_load_stock(names, exclude_load)
	n, i = frappe.qb.DocType("Delivery Note"), frappe.qb.DocType("Delivery Note Item")
	drafts = (
		dict(
			(
				frappe.qb.from_(i)
				.join(n)
				.on(n.name == i.parent)
				.select(i.so_detail, Sum(i.stock_qty))
				.where(
					(n.docstatus == 0)
					& (n.is_return == 0)
					& (n.name != (exclude_note or ""))
					& (n.vuna_shipment_diversion.isnull() | (n.vuna_shipment_diversion == ""))
					& (i.vuna_delivery_load_order.isnull() | (i.vuna_delivery_load_order == ""))
					& i.so_detail.isin(names)
				)
				.groupby(i.so_detail)
			).run()
		)
		if names
		else {}
	)
	s, si = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Invoice Item")
	invoice_drafts = (
		dict(
			(
				frappe.qb.from_(si)
				.join(s)
				.on(s.name == si.parent)
				.select(si.so_detail, Sum(si.stock_qty))
				.where(
					(s.docstatus == 0)
					& (s.is_return == 0)
					& (s.update_stock == 1)
					& (s.name != (exclude_note or ""))
					& si.so_detail.isin(names)
					& (si.delivery_note.isnull() | (si.delivery_note == ""))
				)
				.groupby(si.so_detail)
			).run()
		)
		if names
		else {}
	)
	return {
		row.name: max(
			limits[row.name]
			- flt(row.delivered_qty) * flt(row.conversion_factor)
			- flt(reserved.get(row.name))
			- flt(loads.get(row.name))
			- flt(drafts.get(row.name))
			- flt(invoice_drafts.get(row.name)),
			0,
		)
		for row in order.items
	}


def validate_order(order, diversion):
	require_document_permission(order, "read")
	if (
		order.docstatus != 1
		or order.status in ("Closed", "On Hold", "Cancelled")
		or order.company != diversion.company
		or order.customer != diversion.customer
		or diversion.destination_type != "Customer"
		or order.get("vuna_shipment_diversion")
	):
		frappe.throw(_("Select an open, submitted Sales Order for the diversion customer and company."))
	if order.get("shipping_address_name") and order.shipping_address_name != diversion.delivery_address:
		frappe.throw(_("The Sales Order shipping address must match the approved diversion destination."))


def validate_mapping(diversion, order, mapping=None, exclude_note=None):
	validate_order(order, diversion)
	mapping = (
		mapping if mapping is not None else {row.name: row.get("sales_order_item") for row in diversion.items}
	)
	if set(mapping) != {row.name for row in diversion.items}:
		frappe.throw(_("Map every diversion item to one Sales Order row."))
	by_name = {row.name: row for row in order.items}
	needed = defaultdict(float)
	for row in diversion.items:
		original = by_name.get(mapping[row.name])
		if (
			not original
			or original.item_code != row.item_code
			or original.stock_uom != row.stock_uom
			or not math.isfinite(flt(original.conversion_factor))
			or flt(original.conversion_factor) <= 0
			or not math.isfinite(flt(row.stock_qty))
			or flt(row.stock_qty) <= 0
			or original.get("delivered_by_supplier")
		):
			frappe.throw(_("Map each diverted item to a matching stock item on the selected Sales Order."))
		quantity = flt(row.stock_qty) / flt(original.conversion_factor)
		if (
			frappe.get_cached_value("UOM", original.uom, "must_be_whole_number")
			and abs(quantity - round(quantity)) > 1e-6
		):
			frappe.throw(
				_("The diverted quantity cannot be delivered in whole units of {0}.").format(original.uom)
			)
		needed[original.name] += flt(row.stock_qty)
	capacity = order_capacity(order, diversion.name, exclude_note)
	if any(qty > flt(capacity.get(name)) + 1e-6 for name, qty in needed.items()):
		frappe.throw(
			_(
				"The Sales Order has insufficient uncommitted quantity. Review deliveries, Transport Loads and other diversions."
			)
		)
	return by_name


@frappe.whitelist(methods=["GET"])
def get_existing_order_items(shipment_diversion: str, sales_order: str) -> list[dict]:
	diversion = frappe.get_doc("Shipment Diversion", shipment_diversion)
	require_document_permission(diversion, "write")
	if diversion.docstatus != 1:
		frappe.throw(_("Approve the Shipment Diversion before selecting a Sales Order."))
	order = frappe.get_doc("Sales Order", sales_order)
	validate_order(order, diversion)
	capacity = order_capacity(order, diversion.name)
	return [
		{
			"name": row.name,
			"idx": row.idx,
			"item_code": row.item_code,
			"uom": row.uom,
			"stock_uom": row.stock_uom,
			"available_stock_qty": capacity[row.name],
			"available_qty": capacity[row.name] / flt(row.conversion_factor),
		}
		for row in order.items
		if flt(row.conversion_factor) > 0
		and capacity[row.name] > 1e-6
		and not row.get("delivered_by_supplier")
	]


def _editable_diversion(name):
	from vuna_transport.services.execution.shipment_diversion_documents import (
		document_context,
		existing_document,
	)

	doc = document_context(name)
	if doc.destination_type != "Customer":
		frappe.throw(_("Existing Sales Orders can only be used for customer diversions."))
	if existing_document(doc, "Delivery Note") or doc.get("execution_task"):
		frappe.throw(
			_("Remove the onward Delivery Note and execution links before changing the Sales Order.")
		)
	if doc.get("sales_order") and not doc.get("use_existing_sales_order"):
		frappe.throw(_("Cancel and delete the diversion-created Sales Order before selecting another order."))
	return doc


@frappe.whitelist(methods=["POST"])
def use_existing_sales_order(shipment_diversion: str, sales_order: str, item_rows: dict | str) -> dict:
	doc = _editable_diversion(shipment_diversion)
	# Serialize with load planning and other diversions before checking live capacity.
	order = frappe.get_doc("Sales Order", sales_order, for_update=True)
	mapping = frappe.parse_json(item_rows) if isinstance(item_rows, str) else item_rows
	if not isinstance(mapping, dict) or any(not isinstance(value, str) for value in mapping.values()):
		frappe.throw(_("Select a Sales Order row for every diverted item."))
	validate_mapping(doc, order, mapping)
	for row in doc.items:
		frappe.db.set_value(
			"Shipment Diversion Item", row.name, "sales_order_item", mapping[row.name], update_modified=False
		)
	doc.db_set({"sales_order": order.name, "use_existing_sales_order": 1}, update_modified=True)
	return {"doctype": "Sales Order", "name": order.name}


@frappe.whitelist(methods=["POST"])
def remove_existing_sales_order(shipment_diversion: str) -> None:
	doc = _editable_diversion(shipment_diversion)
	if not doc.get("use_existing_sales_order"):
		return
	frappe.db.get_value("Sales Order", doc.sales_order, "name", for_update=True)
	for row in doc.items:
		frappe.db.set_value(
			"Shipment Diversion Item", row.name, "sales_order_item", None, update_modified=False
		)
	doc.db_set({"sales_order": None, "use_existing_sales_order": 0}, update_modified=True)


def guard_existing_order_removal(order):
	if frappe.db.exists(
		"Shipment Diversion", {"sales_order": order.name, "use_existing_sales_order": 1, "docstatus": 1}
	):
		frappe.throw(
			_("Remove this Sales Order from its active Shipment Diversion before cancelling or deleting it.")
		)


def validate_unreserved_delivery(note, method=None):
	"""An ordinary Delivery Note may use the remainder, but not diversion-reserved stock."""
	if note.get("is_return") or note.get("vuna_shipment_diversion") or note.docstatus == 2:
		return
	invoice = note.get("doctype") == "Sales Invoice"
	if invoice and not note.get("update_stock"):
		return
	order_field = "sales_order" if invoice else "against_sales_order"
	names = {row.get(order_field) for row in note.items if row.get(order_field)}
	for name in sorted(names):
		order = frappe.get_doc("Sales Order", name, for_update=True)
		if not pending_diversion_stock([row.name for row in order.items]):
			continue
		load_names = {note.get("vuna_delivery_load")} - {None, ""}
		load_rows = [
			row.get("vuna_delivery_load_order") for row in note.items if row.get("vuna_delivery_load_order")
		]
		if load_rows:
			load_names.update(
				frappe.get_all("Transport Load Item", filters={"name": ["in", load_rows]}, pluck="parent")
			)
		capacity = order_capacity(order, exclude_note=note.name, exclude_load=load_names)
		needed = defaultdict(float)
		for row in note.items:
			if row.get(order_field) == name and not (invoice and row.get("delivery_note")):
				needed[row.so_detail] += flt(row.stock_qty)
		if any(qty > flt(capacity.get(row)) + 1e-6 for row, qty in needed.items()):
			frappe.throw(
				_(
					"This quantity is reserved for a Shipment Diversion. Deliver it from that diversion or remove its order reservation first."
				)
			)
