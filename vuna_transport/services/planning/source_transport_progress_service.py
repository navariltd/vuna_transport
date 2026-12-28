"""Persist source-level transport coverage independently of ERPNext fulfilment status."""

import frappe
from frappe import _
from frappe.query_builder import Order
from frappe.utils import cint, flt, now_datetime

from vuna_transport.services.demand.item_transport_policy import item_requires_transport
from vuna_transport.services.shared.security_service import require_document_permission

DATA_FIELD = "vuna_transport_progress_data"
EPSILON = 1e-6
SOURCE_DOCTYPES = ("Sales Order", "Material Request", "Purchase Order", "Return Request")


def _planning_rows(source):
	demand, item = frappe.qb.DocType("Transport Demand"), frappe.qb.DocType("Transport Demand Item")
	rows = (
		frappe.qb.from_(item)
		.join(demand)
		.on(item.parent == demand.name)
		.select(item.name, item.source_item, item.sales_order_item, demand.name.as_("document"))
		.where(
			(item.parenttype == "Transport Demand")
			& (demand.source_document_type == "Sales Order")
			& (demand.source_document == source.name)
			& (demand.company == source.company)
			& (demand.docstatus < 2)
			& ((demand.migration_archived == 0) | demand.migration_archived.isnull())
		)
		.run(as_dict=True)
	)
	references = {
		("transport_demand_item", row.name): row.sales_order_item or row.source_item for row in rows
	}
	demands = {row.document for row in rows}
	# Historical loads may still reference a Delivery Order rather than a native demand.
	if frappe.db.exists("DocType", "Delivery Order"):
		legacy, detail = frappe.qb.DocType("Delivery Order"), frappe.qb.DocType("Delivery Order Item")
		old = (
			frappe.qb.from_(detail)
			.join(legacy)
			.on(detail.parent == legacy.name)
			.select(detail.name, detail.sales_order_item)
			.where(
				(detail.parenttype == "Delivery Order")
				& (legacy.sales_order == source.name)
				& (legacy.company == source.company)
				& (legacy.docstatus < 2)
			)
			.run(as_dict=True)
		)
		references.update({("delivery_order_item", row.name): row.sales_order_item for row in old})
	return references, demands


def _graph(source):
	references, demands = _planning_rows(source)
	load, line = frappe.qb.DocType("Transport Load"), frappe.qb.DocType("Transport Load Item")
	native = [name for (kind, name) in references if kind == "transport_demand_item"]
	legacy = [name for (kind, name) in references if kind == "delivery_order_item"]
	loads = []
	if native or legacy:
		loads = (
			frappe.qb.from_(line)
			.join(load)
			.on(line.parent == load.name)
			.select(
				line.name,
				line.transport_demand_item,
				line.delivery_order_item,
				line.allocated_stock_qty,
				line.allocated_quantity,
				line.conversion_factor,
				load.name.as_("document"),
				load.docstatus,
				load.status,
				load.delivery_method,
				load.active_vehicle_allocation,
			)
			.where(
				(line.parenttype == "Transport Load")
				& (load.company == source.company)
				& (load.docstatus < 2)
				& (
					line.transport_demand_item.isin(native or [""])
					| line.delivery_order_item.isin(legacy or [""])
				)
			)
			.run(as_dict=True)
		)
	for row in loads:
		key = (
			("delivery_order_item", row.delivery_order_item)
			if row.delivery_order_item
			else ("transport_demand_item", row.transport_demand_item)
		)
		row.source_item = references.get(key)
	note, detail = frappe.qb.DocType("Delivery Note"), frappe.qb.DocType("Delivery Note Item")
	notes = (
		frappe.qb.from_(detail)
		.join(note)
		.on(detail.parent == note.name)
		.select(
			detail.name,
			detail.so_detail,
			detail.stock_qty,
			detail.conversion_factor,
			detail.vuna_delivery_load_order,
			note.name.as_("document"),
			note.docstatus,
			note.vuna_dispatch_status,
			note.delivery_trip,
		)
		.where(
			(detail.parenttype == "Delivery Note")
			& (detail.against_sales_order == source.name)
			& (note.company == source.company)
			& (note.docstatus < 2)
			& (note.is_return == 0)
		)
		.run(as_dict=True)
	)
	note_names = {row.document for row in notes}
	trip, stop = frappe.qb.DocType("Delivery Trip"), frappe.qb.DocType("Delivery Stop")
	trips = []
	proofs = []
	if note_names:
		trips = (
			frappe.qb.from_(trip)
			.join(stop)
			.on(stop.parent == trip.name)
			.select(
				trip.name.as_("document"),
				trip.docstatus,
				trip.status,
				trip.vuna_actual_start,
				trip.vuna_actual_completion,
				stop.delivery_note,
			)
			.where(
				(stop.parenttype == "Delivery Trip")
				& stop.delivery_note.isin(sorted(note_names))
				& (trip.docstatus < 2)
				& (trip.company == source.company)
			)
			.run(as_dict=True)
		)
		proof, evidence = frappe.qb.DocType("Proof of Delivery"), frappe.qb.DocType("Proof of Delivery Item")
		proofs = (
			frappe.qb.from_(evidence)
			.join(proof)
			.on(evidence.parent == proof.name)
			.join(detail)
			.on(evidence.delivery_note_item == detail.name)
			.select(
				evidence.delivery_note_item,
				evidence.delivered_qty,
				evidence.rejected_qty,
				evidence.conversion_factor,
				proof.name.as_("document"),
				proof.status,
			)
			.where(
				(evidence.parenttype == "Proof of Delivery")
				& (proof.docstatus == 1)
				& (proof.proof_type == "Customer Delivery")
				& (proof.company == source.company)
				& detail.parent.isin(sorted(note_names))
				& (proof.delivery_note == detail.parent)
			)
			.orderby(proof.creation, order=Order.desc)
			.orderby(proof.name, order=Order.desc)
			.run(as_dict=True)
		)
	return {
		"references": references,
		"demands": demands,
		"loads": loads,
		"notes": notes,
		"trips": trips,
		"proofs": proofs,
	}


def _coverage(rows, field):
	complete = sum(row[field] + EPSILON >= row["required"] for row in rows)
	return {
		"percentage": (
			100
			if complete == len(rows)
			else min(
				99.99,
				round(sum(min(max(row[field] / row["required"], 0), 1) for row in rows) / len(rows) * 100, 2),
			)
		)
		if rows
		else 0,
		"complete_lines": complete,
		"total_lines": len(rows),
	}


def summarize(rows, *, docstatus=1, status=None, in_transit=False):
	"""Average per-line coverage, never sum quantities across unlike items or UOMs."""
	metrics = {field: _coverage(rows, field) for field in ("bundled", "dispatched", "accepted")}
	planning = "Not Required" if not rows else "Not Bundled"
	if rows and metrics["bundled"]["complete_lines"] == len(rows):
		planning = "Fully Bundled"
	elif any(row["bundled"] > EPSILON for row in rows):
		planning = "Partially Bundled"
	elif any(row["reserved"] > EPSILON for row in rows):
		planning = "Reserved in Drafts"
	execution = "Not Required" if not rows else "Awaiting Dispatch"
	if rows and metrics["accepted"]["complete_lines"] == len(rows):
		execution = "Delivered"
	elif any(row["accepted"] > EPSILON for row in rows):
		execution = "Partially Delivered"
	elif any(row["rejected"] > EPSILON for row in rows):
		execution = "Delivery Exception"
	elif any(row["dispatched"] > EPSILON for row in rows):
		execution = (
			("In Transit" if in_transit else "Dispatched")
			if metrics["dispatched"]["complete_lines"] == len(rows)
			else "Partially Dispatched"
		)
	if docstatus == 0:
		planning = execution = "Draft"
	elif docstatus == 2:
		planning = execution = "Cancelled"
	elif status == "Closed":
		planning = "Closed"
		if execution in ("Not Required", "Awaiting Dispatch"):
			execution = "Closed"
	return {
		"version": 1,
		"planning_status": planning,
		"execution_status": execution,
		"metrics": metrics,
		"rows": rows,
	}


def build_snapshot(source, graph):
	from vuna_transport.services.demand.source_policy_service import get_source_policy

	preserved = set(graph["references"].values())
	evidenced = {row.delivery_note_item for row in graph["proofs"]}
	executed = {
		row.so_detail
		for row in graph["notes"]
		if row.docstatus == 1
		and (
			row.name in evidenced
			or row.vuna_delivery_load_order
			or row.delivery_trip
			or row.vuna_dispatch_status in ("Loaded", "Dispatched")
		)
	}
	policy = get_source_policy("Sales Order", source.company)
	method = (
		frappe.db.get_value(
			"Delivery Method",
			source.vuna_delivery_method,
			["requires_transport_planning", "transport_arranged_by"],
			as_dict=True,
		)
		if source.get("vuna_delivery_method")
		else None
	)
	# Read policy, never revalidate historical orders against today's configuration.
	planning_enabled = policy.enabled and (
		not method or bool(method.requires_transport_planning or method.transport_arranged_by == "Company")
	)
	by_item = {}
	for item in source.items:
		if item.name not in preserved and not (
			(planning_enabled or item.name in executed) and item_requires_transport(item.item_code)
		):
			continue
		factor = flt(item.conversion_factor) or 1
		quantity = flt(item.stock_qty) or flt(item.qty) * factor
		if quantity <= EPSILON:
			continue
		by_item[item.name] = {
			"source_item": item.name,
			"line_no": item.idx,
			"item_code": item.item_code,
			"item_name": item.item_name,
			"uom": item.uom,
			"stock_uom": item.stock_uom,
			"conversion_factor": factor,
			"required": quantity,
			"reserved": 0,
			"bundled": 0,
			"dispatched": 0,
			"accepted": 0,
			"rejected": 0,
		}
	loads = {row.name: row for row in graph["loads"]}
	for row in graph["loads"]:
		if target := by_item.get(row.source_item):
			quantity = flt(row.allocated_stock_qty) or flt(row.allocated_quantity) * (
				flt(row.conversion_factor) or 1
			)
			target["bundled" if row.docstatus == 1 else "reserved"] += quantity
	proofs = {}
	for row in graph["proofs"]:
		proofs.setdefault(row.delivery_note_item, row)
	departed = {row.delivery_note for row in graph["trips"] if row.docstatus == 1 and row.vuna_actual_start}
	trip_requirements = {}
	for note in graph["notes"]:
		target = by_item.get(note.so_detail)
		if not target or note.docstatus != 1:
			continue
		proof = proofs.get(note.name)
		load = loads.get(note.vuna_delivery_load_order)
		completed_without_trip = False
		if not proof and load and load.docstatus == 1 and load.status == "Completed" and load.delivery_method:
			if load.delivery_method not in trip_requirements:
				trip_requirements[load.delivery_method] = frappe.db.get_value(
					"Delivery Method", load.delivery_method, "requires_delivery_trip"
				)
			requires_trip = trip_requirements[load.delivery_method]
			completed_without_trip = requires_trip is not None and not cint(requires_trip)
		if (
			proof
			or note.vuna_dispatch_status == "Dispatched"
			or note.document in departed
			or completed_without_trip
		):
			target["dispatched"] += flt(note.stock_qty)
		if proof:
			factor = flt(proof.conversion_factor) or flt(note.conversion_factor) or 1
			target["accepted"] += flt(proof.delivered_qty) * factor
			target["rejected"] += flt(proof.rejected_qty) * factor
		elif completed_without_trip:
			target["accepted"] += flt(note.stock_qty)
	for row in by_item.values():
		row["outstanding"] = max(row["required"] - row["accepted"], 0)
	return summarize(
		list(by_item.values()),
		docstatus=source.docstatus,
		status=source.status,
		in_transit=any(
			row.docstatus == 1
			and row.vuna_actual_start
			and not row.vuna_actual_completion
			and row.status != "Completed"
			for row in graph["trips"]
		),
	)


def refresh_sales_order(name):
	if not frappe.get_meta("Sales Order").has_field(DATA_FIELD):
		return
	source = frappe.get_doc("Sales Order", name, for_update=True)
	snapshot = build_snapshot(source, _graph(source))
	_persist(source, snapshot)


def _persist(source, snapshot):
	if source.get(DATA_FIELD) and frappe.parse_json(source.get(DATA_FIELD)) == snapshot:
		return
	frappe.db.set_value(
		source.doctype,
		source.name,
		{
			DATA_FIELD: frappe.as_json(snapshot),
			"vuna_transport_planning_status": snapshot["planning_status"],
			"vuna_transport_execution_status": snapshot["execution_status"],
			"vuna_transport_progress_updated_on": now_datetime(),
		},
		update_modified=False,
	)
	frappe.publish_realtime(
		"vuna_transport_progress",
		{"sales_order": source.name}
		if source.doctype == "Sales Order"
		else {"source_doctype": source.doctype, "source_name": source.name},
		doctype=source.doctype,
		docname=source.name,
		after_commit=True,
	)


def backfill_progress():
	for name in frappe.get_all("Sales Order", filters={"docstatus": 1}, pluck="name"):
		refresh_sales_order(name)


def refresh_source(source_doctype, name):
	if source_doctype not in SOURCE_DOCTYPES or not frappe.get_meta(source_doctype).has_field(DATA_FIELD):
		return
	if source_doctype == "Sales Order":
		return refresh_sales_order(name)
	from vuna_transport.services.planning import movement_source_progress_service as movement

	source = frappe.get_doc(source_doctype, name, for_update=True)
	_persist(source, movement.build_snapshot(source, movement.graph(source)))


def backfill_other_sources():
	for kind in SOURCE_DOCTYPES[1:]:
		for name in frappe.get_all(kind, filters={"docstatus": 1}, pluck="name"):
			refresh_source(kind, name)


def _source_names(doc):
	if doc.doctype == "Sales Order":
		return {doc.name}
	if doc.doctype == "Transport Demand":
		return {doc.source_document} if doc.source_document_type == "Sales Order" else set()
	if doc.doctype == "Delivery Order":
		return {doc.sales_order} if doc.get("sales_order") else set()
	if doc.doctype == "Delivery Note":
		return {row.against_sales_order for row in doc.get("items") or [] if row.get("against_sales_order")}
	if doc.doctype == "Proof of Delivery":
		if doc.get("proof_type") != "Customer Delivery" or not doc.get("delivery_note"):
			return set()
		notes = [doc.delivery_note]
	elif doc.doctype == "Delivery Trip":
		notes = [row.delivery_note for row in doc.get("delivery_stops") or [] if row.get("delivery_note")]
	elif doc.doctype == "Transport Load":
		refs = [
			row.get("transport_demand_item")
			for row in doc.get("delivery_orders") or []
			if row.get("transport_demand_item")
		]
		old = [
			row.get("delivery_order_item")
			for row in doc.get("delivery_orders") or []
			if row.get("delivery_order_item")
		]
		items = set()
		for kind, names in (("Transport Demand Item", refs), ("Delivery Order Item", old)):
			if names:
				items.update(frappe.get_all(kind, filters={"name": ["in", names]}, pluck="sales_order_item"))
		return (
			set(
				frappe.get_all(
					"Sales Order Item", filters={"name": ["in", list(items - {None, ""})]}, pluck="parent"
				)
			)
			if items - {None, ""}
			else set()
		)
	else:
		return set()
	return (
		set(
			frappe.get_all(
				"Delivery Note Item",
				filters={"parent": ["in", notes], "parenttype": "Delivery Note"},
				pluck="against_sales_order",
			)
		)
		- {None, ""}
		if notes
		else set()
	)


def sync_document(doc, method=None):
	if not isinstance(getattr(doc, "doctype", None), str):
		return
	if not frappe.get_meta("Sales Order").has_field(DATA_FIELD):
		return
	names = _source_names(doc)
	previous = doc.get_doc_before_save()
	if previous:
		names |= _source_names(previous)
	for name in sorted(names):
		if frappe.db.exists("Sales Order", name):
			refresh_sales_order(name)
	from vuna_transport.services.planning.movement_source_progress_events import source_pairs

	pairs = source_pairs(doc)
	if previous:
		pairs |= source_pairs(previous)
	for kind, name in sorted(pairs):
		if kind != "Sales Order" and frappe.db.exists(kind, name):
			refresh_source(kind, name)


def _visible_movements(source, graph):
	groups = {
		"Transport Demand": graph["demands"],
		"Transport Load": {row.document for row in graph["loads"]},
		"Vehicle Allocation": {
			row.active_vehicle_allocation for row in graph["loads"] if row.active_vehicle_allocation
		},
		"Delivery Note": {row.document for row in graph["notes"]},
		"Delivery Trip": {row.document for row in graph["trips"]},
		"Proof of Delivery": {row.document for row in graph["proofs"]},
	}
	return visible_movements(source, groups)


def visible_movements(source, groups):
	movements = []
	for kind, names in groups.items():
		if not names or not frappe.has_permission(kind, "read"):
			continue
		meta = frappe.get_meta(kind)
		has_status = meta.has_field("status")
		for row in frappe.get_list(
			kind,
			filters={"name": ["in", sorted(names)], "company": source.company},
			fields=["name", "status", "docstatus"] if has_status else ["name", "docstatus"],
			order_by="creation desc",
			limit_page_length=100,
		):
			if frappe.has_permission(kind, "read", doc=row.name):
				movements.append(
					{
						"doctype": kind,
						"name": row.name,
						"status": "Draft"
						if row.docstatus == 0 and meta.is_submittable
						else row.get("status") or "Submitted",
					}
				)
	return movements


@frappe.whitelist()
def get_sales_order_progress(sales_order: str) -> dict:
	"""Read saved stock-unit coverage; conversion_factor maps it to each order UOM.

	This endpoint never recomputes or writes progress.
	"""
	source = frappe.get_doc("Sales Order", sales_order)
	require_document_permission(source, "read")
	snapshot = frappe.parse_json(source.get(DATA_FIELD)) if source.get(DATA_FIELD) else None
	return {
		"snapshot": snapshot,
		"docstatus": source.docstatus,
		"updated_on": source.get("vuna_transport_progress_updated_on"),
		"movements": _visible_movements(source, _graph(source)) if snapshot else [],
	}


@frappe.whitelist()
def get_source_progress(source_doctype: str, source_name: str) -> dict:
	if source_doctype not in SOURCE_DOCTYPES:
		frappe.throw(_("Transport progress is not supported for this document type."))
	if source_doctype == "Sales Order":
		return get_sales_order_progress(source_name)
	from vuna_transport.services.planning import movement_source_progress_service as movement

	source = frappe.get_doc(source_doctype, source_name)
	require_document_permission(source, "read")
	snapshot = frappe.parse_json(source.get(DATA_FIELD)) if source.get(DATA_FIELD) else None
	groups = movement.related_groups(source, movement.graph(source)) if snapshot else {}
	return {
		"snapshot": snapshot,
		"docstatus": source.docstatus,
		"updated_on": source.get("vuna_transport_progress_updated_on"),
		"movements": visible_movements(source, groups),
	}
