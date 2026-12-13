"""Resolve exact source links for lifecycle updates, including reverse stock legs."""

import frappe

OTHER_SOURCES = ("Material Request", "Purchase Order", "Return Request")


def _demands(names):
	if not names:
		return set()
	return {
		(row.source_document_type, row.source_document)
		for row in frappe.get_all(
			"Transport Demand",
			filters={"name": ["in", sorted(names)], "source_document_type": ["in", OTHER_SOURCES]},
			fields=["source_document_type", "source_document"],
		)
		if row.source_document_type in OTHER_SOURCES and row.source_document
	}


def _parents(kind, names, field="parent"):
	return (
		set(frappe.get_all(kind, filters={"name": ["in", sorted(names)]}, pluck=field)) - {None, ""}
		if names
		else set()
	)


def source_pairs(doc):
	kind = doc.doctype
	if kind in OTHER_SOURCES:
		return {(kind, doc.name)}
	pairs, demands = set(), set()
	if kind == "Transport Demand":
		return (
			{(doc.source_document_type, doc.source_document)}
			if doc.source_document_type in OTHER_SOURCES
			else set()
		)
	if kind == "Transport Load":
		demands.update(
			row.transport_demand for row in doc.get("delivery_orders") or [] if row.get("transport_demand")
		)
	if kind == "Transport Trip Task":
		if doc.get("transport_demand"):
			demands.add(doc.transport_demand)
		if doc.get("return_request"):
			pairs.add(("Return Request", doc.return_request))
	if kind == "Delivery Trip":
		for task in frappe.get_all(
			"Transport Trip Task",
			filters={"delivery_trip": doc.name},
			fields=["transport_demand", "return_request"],
		):
			if task.transport_demand:
				demands.add(task.transport_demand)
			if task.return_request:
				pairs.add(("Return Request", task.return_request))
	if kind == "Proof of Delivery":
		if doc.get("return_request"):
			pairs.add(("Return Request", doc.return_request))
		if doc.get("transport_trip_task"):
			task = frappe.db.get_value(
				"Transport Trip Task",
				doc.transport_trip_task,
				["transport_demand", "return_request"],
				as_dict=True,
			)
			if task and task.transport_demand:
				demands.add(task.transport_demand)
			if task and task.return_request:
				pairs.add(("Return Request", task.return_request))
	if kind == "Purchase Receipt":
		pairs.update(
			("Purchase Order", row.purchase_order)
			for row in doc.get("items") or []
			if row.get("purchase_order")
		)
	if kind in ("Return Inspection", "Shipment Diversion") and doc.get("return_request"):
		pairs.add(("Return Request", doc.return_request))
	if kind in ("Delivery Note", "Sales Invoice", "Stock Entry") and doc.get("vuna_return_request"):
		pairs.add(("Return Request", doc.vuna_return_request))
	if kind == "Stock Entry":
		items = list(doc.get("items") or [])
		originals = {row.ste_detail for row in items if row.get("ste_detail")}
		if originals:
			items += frappe.get_all(
				"Stock Entry Detail",
				filters={"name": ["in", sorted(originals)]},
				fields=[
					"material_request_item",
					"vuna_return_request_item",
					"vuna_return_inspection",
					"vuna_supplier_receipt_item",
				],
			)
		for table, column, source in (
			("Material Request Item", "material_request_item", "Material Request"),
			("Return Request Item", "vuna_return_request_item", "Return Request"),
			("Return Inspection", "vuna_return_inspection", "Return Request"),
			("Purchase Receipt Item", "vuna_supplier_receipt_item", "Purchase Order"),
		):
			refs = {row.get(column) for row in items if row.get(column)}
			field = (
				"return_request"
				if table == "Return Inspection"
				else "purchase_order"
				if table == "Purchase Receipt Item"
				else "parent"
			)
			pairs.update((source, name) for name in _parents(table, refs, field))
	return pairs | _demands(demands)
