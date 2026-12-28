"""Receipt- and collection-aware dashboards for transfer, purchase and return sources."""

from collections import defaultdict

import frappe
from frappe.utils import cint, flt

from vuna_transport.services.demand.item_transport_policy import item_requires_transport

EPSILON = 1e-6


def graph(source):
	demand, item = frappe.qb.DocType("Transport Demand"), frappe.qb.DocType("Transport Demand Item")
	planned = (
		frappe.qb.from_(item)
		.join(demand)
		.on(item.parent == demand.name)
		.select(item.name, item.source_item, demand.name.as_("document"))
		.where(
			(item.parenttype == "Transport Demand")
			& (demand.company == source.company)
			& (demand.source_document_type == source.doctype)
			& (demand.source_document == source.name)
			& (demand.docstatus < 2)
			& ((demand.migration_archived == 0) | demand.migration_archived.isnull())
		)
		.run(as_dict=True)
	)
	refs = {row.name: row.source_item for row in planned}
	demands = {row.document for row in planned}
	load, detail = frappe.qb.DocType("Transport Load"), frappe.qb.DocType("Transport Load Item")
	loads = (
		(
			frappe.qb.from_(detail)
			.join(load)
			.on(detail.parent == load.name)
			.select(
				detail.name,
				detail.transport_demand_item,
				detail.allocated_stock_qty,
				detail.allocated_quantity,
				detail.conversion_factor,
				load.name.as_("document"),
				load.docstatus,
				load.active_vehicle_allocation,
			)
			.where(
				(detail.parenttype == "Transport Load")
				& detail.transport_demand_item.isin(list(refs) or [""])
				& (load.docstatus < 2)
				& (load.company == source.company)
			)
			.run(as_dict=True)
		)
		if refs
		else []
	)
	task, cargo, trip = (
		frappe.qb.DocType(name)
		for name in ("Transport Trip Task", "Transport Trip Task Item", "Delivery Trip")
	)
	condition = task.transport_demand.isin(sorted(demands) or [""])
	if source.doctype == "Return Request":
		condition |= task.return_request == source.name
	tasks = (
		frappe.qb.from_(cargo)
		.join(task)
		.on(cargo.parent == task.name)
		.join(trip)
		.on(task.delivery_trip == trip.name)
		.select(
			task.name.as_("document"),
			task.delivery_trip,
			task.task_type,
			task.status,
			task.direct_assignment,
			trip.docstatus.as_("trip_docstatus"),
			cargo.transport_demand_item,
			cargo.return_request_item,
			cargo.stock_qty,
		)
		.where(
			condition
			& (cargo.parenttype == "Transport Trip Task")
			& (task.status != "Cancelled")
			& (task.company == source.company)
			& (trip.company == source.company)
			& (trip.docstatus < 2)
		)
		.run(as_dict=True)
	)
	proof, evidence = frappe.qb.DocType("Proof of Delivery"), frappe.qb.DocType("Proof of Delivery Item")
	proof_condition = proof.transport_trip_task.isin(sorted({row.document for row in tasks}) or [""])
	if source.doctype == "Return Request":
		proof_condition |= proof.return_request == source.name
	proofs = (
		frappe.qb.from_(evidence)
		.join(proof)
		.on(evidence.parent == proof.name)
		.select(
			evidence.source_row,
			evidence.stock_qty,
			evidence.delivered_qty,
			evidence.rejected_qty,
			evidence.conversion_factor,
			proof.name.as_("document"),
			proof.proof_type,
			proof.transport_trip_task,
		)
		.where(
			proof_condition
			& (evidence.parenttype == "Proof of Delivery")
			& (proof.company == source.company)
			& (proof.docstatus == 1)
			& proof.proof_type.isin(
				["Transfer Dispatch", "Transfer Receipt", "Supplier Pickup", "Return Pickup"]
			)
		)
		.run(as_dict=True)
	)
	groups = {
		"Transport Demand": demands,
		"Transport Load": {row.document for row in loads},
		"Vehicle Allocation": {
			row.active_vehicle_allocation for row in loads if row.active_vehicle_allocation
		},
		"Transport Trip Task": {row.document for row in tasks},
		"Delivery Trip": {row.delivery_trip for row in tasks},
		"Proof of Delivery": {row.document for row in proofs},
	}
	return {"refs": refs, "loads": loads, "tasks": tasks, "proofs": proofs, "groups": groups}


def _rows(source, data):
	from vuna_transport.services.demand.source_policy_service import get_source_policy

	method_name = source.get(
		"delivery_method" if source.doctype == "Return Request" else "vuna_delivery_method"
	)
	method = (
		frappe.db.get_value("Delivery Method", method_name, "transport_arranged_by") if method_name else None
	)
	enabled = get_source_policy(source.doctype, source.company).enabled and method == "Company"
	if source.doctype == "Material Request" and source.material_request_type != "Material Transfer":
		enabled = False
	result = {}
	for item in source.items:
		if (
			source.doctype != "Return Request"
			and item.name not in data["refs"].values()
			and not (enabled and item_requires_transport(item.item_code))
		):
			continue
		factor = flt(item.conversion_factor) or 1
		quantity = (
			flt(item.requested_return_qty) * factor
			if source.doctype == "Return Request"
			else flt(item.stock_qty)
		)
		if quantity <= EPSILON:
			continue
		result[item.name] = dict(
			source_item=item.name,
			line_no=item.idx,
			item_code=item.item_code,
			item_name=item.item_name,
			uom=item.uom,
			stock_uom=item.stock_uom,
			conversion_factor=factor,
			required=quantity,
			reserved=0,
			bundled=0,
			dispatched=0,
			sent=0,
			collected=0,
			received=0,
			rejected=0,
			inspected=0,
			accepted=0,
			transferred=0,
			transfer_reserved=0,
			diverted=0,
		)
	for row in data["loads"]:
		if target := result.get(data["refs"].get(row.transport_demand_item)):
			target["bundled" if row.docstatus == 1 else "reserved"] += flt(row.allocated_stock_qty) or flt(
				row.allocated_quantity
			) * (flt(row.conversion_factor) or 1)
	# Direct task assignment bypasses load bundling but still reserves real pickup work.
	for row in data["tasks"]:
		if row.direct_assignment and (
			target := result.get(row.return_request_item or data["refs"].get(row.transport_demand_item))
		):
			target["bundled" if row.trip_docstatus == 1 else "reserved"] += flt(row.stock_qty)
	return result


def _stock_rows(source):
	entry, item, outgoing = (
		frappe.qb.DocType("Stock Entry"),
		frappe.qb.DocType("Stock Entry Detail"),
		frappe.qb.DocType("Stock Entry Detail").as_("outgoing_row"),
	)
	names = [row.name for row in source.items]
	return (
		(
			frappe.qb.from_(item)
			.join(entry)
			.on(item.parent == entry.name)
			.left_join(outgoing)
			.on(item.ste_detail == outgoing.name)
			.select(
				item.name,
				item.material_request_item,
				outgoing.material_request_item.as_("outgoing_request_item"),
				item.transfer_qty,
				item.t_warehouse,
				entry.name.as_("document"),
				entry.docstatus,
				entry.add_to_transit,
			)
			.where(
				(item.parenttype == "Stock Entry")
				& (entry.company == source.company)
				& (entry.docstatus < 2)
				& (entry.purpose == "Material Transfer")
				& (item.material_request_item.isin(names) | outgoing.material_request_item.isin(names))
			)
			.run(as_dict=True)
		)
		if names
		else []
	)


def _transfer(source, data, rows):
	stocks = _stock_rows(source)
	data["groups"]["Stock Entry"] = {row.document for row in stocks}
	warehouses = {item.name: item.warehouse or source.get("set_warehouse") for item in source.items}
	by_stock = {row.name: row.material_request_item or row.outgoing_request_item for row in stocks}
	for stock in stocks:
		if stock.docstatus != 1 or not (target := rows.get(by_stock[stock.name])):
			continue
		if stock.add_to_transit:
			target["sent"] += flt(stock.transfer_qty)
		elif stock.t_warehouse == warehouses.get(target["source_item"]):
			target["received"] += flt(stock.transfer_qty)
	for row in rows.values():
		row["sent"] = max(row["sent"], row["received"])
	for proof in data["proofs"]:
		if proof.proof_type == "Transfer Receipt" and (target := rows.get(by_stock.get(proof.source_row))):
			target["rejected"] += flt(proof.rejected_qty) * (flt(proof.conversion_factor) or 1)


def _purchase(source, data, rows):
	receipt, item, warehouse = (
		frappe.qb.DocType(name) for name in ("Purchase Receipt", "Purchase Receipt Item", "Warehouse")
	)
	receipts = (
		frappe.qb.from_(item)
		.join(receipt)
		.on(item.parent == receipt.name)
		.left_join(warehouse)
		.on(item.warehouse == warehouse.name)
		.select(
			item.name,
			item.purchase_order_item,
			item.stock_qty,
			item.received_qty,
			item.rejected_qty,
			item.conversion_factor,
			warehouse.warehouse_type,
			receipt.name.as_("document"),
			receipt.docstatus,
			receipt.vuna_pickup_task,
			receipt.vuna_pickup_transit_warehouse,
		)
		.where(
			(item.parenttype == "Purchase Receipt")
			& (item.purchase_order == source.name)
			& (receipt.company == source.company)
			& (receipt.supplier == source.supplier)
			& (receipt.docstatus < 2)
			& (receipt.is_return == 0)
		)
		.run(as_dict=True)
	)
	data["groups"]["Purchase Receipt"] = {row.document for row in receipts}
	vehicle_receipts = {
		row.name: row
		for row in receipts
		if row.docstatus == 1 and (row.vuna_pickup_transit_warehouse or row.warehouse_type == "Transit")
	}
	by_receipt_item = {name: row.purchase_order_item for name, row in vehicle_receipts.items()}
	collected = defaultdict(lambda: [0.0, 0.0])
	for proof in data["proofs"]:
		if proof.proof_type == "Supplier Pickup" and proof.source_row in rows:
			collected[(proof.transport_trip_task, proof.source_row)][0] += flt(proof.delivered_qty) * (
				flt(proof.conversion_factor) or 1
			)
	for receipt_row in receipts:
		if receipt_row.docstatus != 1 or not (target := rows.get(receipt_row.purchase_order_item)):
			continue
		qty = max(
			flt(receipt_row.stock_qty),
			flt(receipt_row.received_qty) * (flt(receipt_row.conversion_factor) or 1),
		)
		collected[(receipt_row.vuna_pickup_task or receipt_row.document, receipt_row.purchase_order_item)][
			1
		] += qty
		if not receipt_row.vuna_pickup_transit_warehouse and receipt_row.warehouse_type != "Transit":
			target["received"] += qty
			target["rejected"] += flt(receipt_row.rejected_qty) * (flt(receipt_row.conversion_factor) or 1)
	for (_collection, key), quantities in collected.items():
		rows[key]["collected"] += max(quantities)
	entry, detail, target_wh = (
		frappe.qb.DocType("Stock Entry"),
		frappe.qb.DocType("Stock Entry Detail"),
		frappe.qb.DocType("Warehouse"),
	)
	transfers = (
		(
			frappe.qb.from_(detail)
			.join(entry)
			.on(detail.parent == entry.name)
			.join(target_wh)
			.on(detail.t_warehouse == target_wh.name)
			.select(
				detail.vuna_supplier_receipt_item,
				detail.transfer_qty,
				entry.name.as_("document"),
				entry.docstatus,
				entry.vuna_supplier_purchase_receipt,
			)
			.where(
				(detail.parenttype == "Stock Entry")
				& detail.vuna_supplier_receipt_item.isin(list(by_receipt_item) or [""])
				& (entry.company == source.company)
				& (entry.docstatus < 2)
				& (entry.purpose == "Material Transfer")
				& ((target_wh.warehouse_type != "Transit") | target_wh.warehouse_type.isnull())
			)
			.run(as_dict=True)
		)
		if vehicle_receipts
		else []
	)
	data["groups"]["Stock Entry"] = {row.document for row in transfers}
	for transfer in transfers:
		if (
			transfer.docstatus == 1
			and transfer.vuna_supplier_purchase_receipt
			== vehicle_receipts[transfer.vuna_supplier_receipt_item].document
		) and (target := rows.get(by_receipt_item.get(transfer.vuna_supplier_receipt_item))):
			target["received"] += flt(transfer.transfer_qty)


def _returns(source, data, rows):
	for proof in data["proofs"]:
		if proof.proof_type == "Return Pickup" and (target := rows.get(proof.source_row)):
			target["collected"] += flt(proof.delivered_qty) * (flt(proof.conversion_factor) or 1)
	original = (
		frappe.get_doc("Proof of Delivery", source.proof_of_delivery)
		if source.get("proof_of_delivery") and source.get("return_context") != "Depot"
		else None
	)
	original_items = (
		{row.delivery_note_item: row for row in original.items if row.delivery_note_item}
		if original and original.docstatus == 1
		else {}
	)
	by_proof_item = {row.name: row for row in original.items} if original and original.docstatus == 1 else {}
	for item in source.items:
		if not (target := rows.get(item.name)):
			continue
		target["received"] = flt(item.received_qty) * target["conversion_factor"]
		if source.get("custody") in (
			"Still With Vehicle",
			"Returned To Depot",
			"Transferred To Another Vehicle",
			"Held By Transporter",
		) and (
			evidence := by_proof_item.get(item.source_pod_item) or original_items.get(item.delivery_note_item)
		):
			quantity = (
				evidence.delivered_qty
				if original.proof_type == "Unplanned Collection" and item.source_pod_item
				else evidence.rejected_qty
			)
			target["collected"] = max(
				target["collected"],
				min(target["required"], flt(quantity) * (flt(evidence.conversion_factor) or 1)),
			)
		target["collected"] = max(target["collected"], target["received"])
	inspections = frappe.get_all(
		"Return Inspection",
		filters={"return_request": source.name, "company": source.company, "docstatus": ["!=", 2]},
		pluck="name",
	)
	data["groups"]["Return Inspection"] = set(inspections)
	by_origin = {
		("Delivery Note Item", item.delivery_note_item): item.name
		for item in source.items
		if item.delivery_note_item
	}
	by_origin.update(
		{
			("Sales Invoice Item", item.sales_invoice_item): item.name
			for item in source.items
			if item.sales_invoice_item
		}
	)
	for name in inspections:
		inspection = frappe.get_doc("Return Inspection", name)
		if inspection.docstatus != 1:
			continue
		for result in inspection.results:
			key = result.return_request_item
			if key not in rows:
				kind, reference, original_field = (
					("Delivery Note Item", result.delivery_note_item, "dn_detail")
					if result.delivery_note_item
					else ("Sales Invoice Item", result.sales_invoice_item, "sales_invoice_item")
				)
				key = (
					by_origin.get((kind, frappe.db.get_value(kind, reference, original_field)))
					if reference
					else None
				)
			if target := rows.get(key):
				target["inspected"] += flt(result.inspection_qty)
				target["accepted" if result.result == "Accepted" else "rejected"] += flt(
					result.inspection_qty
				)
				target["transferred"] += flt(result.transferred_stock_qty)
				target["transfer_reserved"] += flt(result.reserved_stock_qty)
	diversion, cargo = frappe.qb.DocType("Shipment Diversion"), frappe.qb.DocType("Shipment Diversion Item")
	diverted = (
		frappe.qb.from_(cargo)
		.join(diversion)
		.on(cargo.parent == diversion.name)
		.select(cargo.return_request_item, cargo.stock_qty, diversion.name.as_("document"))
		.where(
			(cargo.parenttype == "Shipment Diversion")
			& (diversion.return_request == source.name)
			& (diversion.company == source.company)
			& (diversion.docstatus == 1)
			& (diversion.previous_diversion.isnull() | (diversion.previous_diversion == ""))
		)
		.run(as_dict=True)
	)
	data["groups"]["Shipment Diversion"] = {row.document for row in diverted}
	for item in diverted:
		if target := rows.get(item.return_request_item):
			target["diverted"] += flt(item.stock_qty)
	for row in rows.values():
		row["inspection_required"] = max(row["received"] - row["diverted"], 0)


def build_snapshot(source, data):
	from vuna_transport.services.planning.source_transport_progress_service import _coverage, summarize

	rows = _rows(source, data)
	if source.doctype == "Material Request":
		_transfer(source, data, rows)
		measures = [
			("bundled", "Bundled", "required"),
			("sent", "Sent", "required"),
			("received", "Received", "required"),
		]
		columns = [
			("required", "Required"),
			("bundled", "Bundled"),
			("sent", "Sent"),
			("received", "Received"),
			("rejected", "Rejected"),
			("outstanding", "Outstanding"),
		]
		footnote = "Sent and received quantities follow submitted warehouse movements; in-transit stock is not a destination receipt."
	elif source.doctype == "Purchase Order":
		_purchase(source, data, rows)
		measures = [
			("bundled", "Planned", "required"),
			("collected", "Collected", "required"),
			("received", "Received", "required"),
		]
		columns = [
			("required", "Ordered"),
			("bundled", "Planned"),
			("collected", "Collected"),
			("received", "Received"),
			("rejected", "Rejected"),
			("outstanding", "Outstanding"),
		]
		footnote = "A Purchase Receipt into vehicle stock confirms collection, not warehouse arrival. Supplier returns are tracked separately."
	else:
		_returns(source, data, rows)
		measures = [
			("collected", "In Custody", "required"),
			("received", "Received", "required"),
			("inspected", "Inspected", "inspection_required"),
			("transferred", "Transferred", "inspected"),
		]
		columns = [
			("required", "Requested"),
			("collected", "In Custody"),
			("received", "Received"),
			("accepted", "Accepted"),
			("rejected", "Rejected"),
			("transferred", "Transferred"),
			("diverted", "Diverted"),
			("outstanding", "Outstanding"),
		]
		footnote = "Inspection coverage is measured against received stock eligible for inspection; transfer coverage uses inspected stock. Diversions follow their own workflow."
	for row in rows.values():
		row["outstanding"] = max(
			row["required"]
			- row["received"]
			- (
				row["diverted"]
				if source.doctype == "Return Request" and source.get("return_context") == "Depot"
				else 0
			),
			0,
		)
	values = list(rows.values())
	summary = summarize(values, docstatus=source.docstatus, status=source.status)
	summary["metrics"] = {}
	for field, _label, denominator in measures:
		normalized = [{**row, "required": row[denominator]} for row in values if row[denominator] > EPSILON]
		summary["metrics"][field] = _coverage(normalized, field)
		if (
			source.doctype == "Return Request"
			and field in ("inspected", "transferred")
			and values
			and all(row["diverted"] + EPSILON >= row["required"] for row in values)
		):
			summary["metrics"][field]["not_applicable"] = True
	if source.doctype == "Return Request":
		summary["planning_status"] = (
			"Collection Complete"
			if values and all(row["collected"] + EPSILON >= row["required"] for row in values)
			else "Pickup Assigned"
			if any(task.trip_docstatus == 1 for task in data["tasks"])
			else "Pickup Not Assigned"
		)
		summary["execution_status"] = source.status
	elif values:
		received = summary["metrics"]["received"]
		summary["execution_status"] = (
			"Received with Exceptions"
			if received["complete_lines"] == len(values) and any(row["rejected"] > EPSILON for row in values)
			else "Received"
			if received["complete_lines"] == len(values)
			else "Partially Received"
			if any(row["received"] > EPSILON for row in values)
			else "Stock In Transit"
			if any(row["sent"] or row["collected"] for row in values)
			else "Awaiting Dispatch"
			if source.doctype == "Material Request"
			else "Awaiting Collection"
		)
	if source.docstatus == 0:
		summary["planning_status"] = summary["execution_status"] = "Draft"
	elif source.docstatus == 2:
		summary["planning_status"] = summary["execution_status"] = "Cancelled"
	elif source.status in ("Closed", "Stopped"):
		summary["execution_status"] = source.status
	summary["layout"] = {
		"metrics": [(field, label) for field, label, _denominator in measures],
		"columns": columns,
		"footnote": footnote,
	}
	return summary


def related_groups(source, data):
	groups = data["groups"]
	if source.doctype == "Material Request":
		groups["Stock Entry"] = {row.document for row in _stock_rows(source)}
	elif source.doctype == "Purchase Order":
		item, receipt = frappe.qb.DocType("Purchase Receipt Item"), frappe.qb.DocType("Purchase Receipt")
		rows = (
			frappe.qb.from_(item)
			.join(receipt)
			.on(item.parent == receipt.name)
			.select(item.name, receipt.name.as_("document"))
			.where(
				(item.parenttype == "Purchase Receipt")
				& (item.purchase_order == source.name)
				& (receipt.company == source.company)
				& (receipt.docstatus < 2)
				& (receipt.is_return == 0)
			)
			.run(as_dict=True)
		)
		groups["Purchase Receipt"] = {row.document for row in rows}
		entry, detail = frappe.qb.DocType("Stock Entry"), frappe.qb.DocType("Stock Entry Detail")
		groups["Stock Entry"] = (
			set(
				frappe.qb.from_(entry)
				.join(detail)
				.on(detail.parent == entry.name)
				.select(entry.name)
				.distinct()
				.where(
					(entry.company == source.company)
					& (entry.docstatus < 2)
					& (detail.parenttype == "Stock Entry")
					& detail.vuna_supplier_receipt_item.isin([row.name for row in rows] or [""])
				)
				.run(pluck=True)
			)
			if rows
			else set()
		)
	else:
		for kind, field in (
			("Return Inspection", "return_request"),
			("Shipment Diversion", "return_request"),
			("Delivery Note", "vuna_return_request"),
			("Sales Invoice", "vuna_return_request"),
		):
			groups[kind] = set(
				frappe.get_all(
					kind,
					filters={field: source.name, "company": source.company, "docstatus": ["!=", 2]},
					pluck="name",
				)
			)
		from vuna_transport.services.execution.return_connections_service import _stock_entries

		groups["Stock Entry"] = set(_stock_entries(source))
	return groups
