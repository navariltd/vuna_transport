"""Connections across header, item-level and allocation child-table lineage."""

import frappe
from frappe import _
from frappe.desk.notifications import get_filters_for
from frappe.desk.notifications import get_open_count as standard_open_count

from vuna_transport.services.shared.security_service import require_document_permission

TARGETS = {
	"Delivery Note": {"Transport Load", "Vehicle Allocation"},
	"Transport Load": {"Delivery Note", "Vehicle Allocation"},
	"Vehicle Allocation": {"Transport Load", "Delivery Note"},
}
METHOD = "vuna_transport.services.execution.transport_connections_service.get_open_count"


def _notes_for_loads(names):
	if not names:
		return set()
	note, item, load_item = (
		frappe.qb.DocType("Delivery Note"),
		frappe.qb.DocType("Delivery Note Item"),
		frappe.qb.DocType("Transport Load Item"),
	)
	# Connections are an audit view: include returns and cancelled documents too.
	return set(
		frappe.qb.from_(note)
		.left_join(item)
		.on((item.parent == note.name) & (item.parenttype == "Delivery Note"))
		.left_join(load_item)
		.on((load_item.name == item.vuna_delivery_load_order) & (load_item.parenttype == "Transport Load"))
		.select(note.name)
		.distinct()
		.where(note.vuna_delivery_load.isin(list(names)) | load_item.parent.isin(list(names)))
		.run(pluck=True)
	)


def _allocations_for(loads, notes):
	names = set()
	if loads:
		names.update(
			frappe.get_all(
				"Vehicle Allocation Load",
				filters={"parenttype": "Vehicle Allocation", "delivery_load": ["in", sorted(loads)]},
				pluck="parent",
			)
		)
		names.update(
			frappe.get_all(
				"Transport Load", filters={"name": ["in", sorted(loads)]}, pluck="active_vehicle_allocation"
			)
		)
	if notes:
		names.update(
			frappe.get_all(
				"Transport Handover Note",
				filters={"parenttype": "Vehicle Allocation", "delivery_note": ["in", sorted(notes)]},
				pluck="parent",
			)
		)
	return names - {None, ""}


def _relationships(doc):
	from vuna_transport.services.execution.delivery_note_transporter_service import note_loads
	from vuna_transport.services.fleet.vehicle_allocation_service import get_allocation_load_names

	if doc.doctype == "Delivery Note":
		loads = note_loads(doc)
		return {"Transport Load": loads, "Vehicle Allocation": _allocations_for(loads, {doc.name})}
	if doc.doctype == "Transport Load":
		loads = {doc.name}
		notes = _notes_for_loads(loads)
		return {"Delivery Note": notes, "Vehicle Allocation": _allocations_for(loads, notes)}
	if doc.get("transport_handover"):
		from vuna_transport.services.execution.handover_allocation_service import note_load_names

		notes = {row.delivery_note for row in doc.get("handover_notes") or [] if row.delivery_note}
		loads = set(note_load_names(sorted(notes))) if notes else set()
	else:
		loads = set(get_allocation_load_names(doc))
		notes = _notes_for_loads(loads)
	return {"Transport Load": loads, "Delivery Note": notes}


def _visible_names(doctype, names, company):
	names = sorted(set(names) - {None, ""})
	if not names or not frappe.has_permission(doctype, "read"):
		return []
	rows = frappe.get_list(
		doctype,
		filters={"name": ["in", names], "company": company},
		pluck="name",
		order_by="name",
		limit_page_length=0,
	)
	return sorted({name for name in rows if frappe.has_permission(doctype, "read", doc=name)})


def _badge(doctype, candidates, company):
	names = _visible_names(doctype, candidates, company)
	filters = get_filters_for(doctype)
	open_names = (
		frappe.get_list(
			doctype,
			filters={**filters, "name": ["in", names], "company": company},
			pluck="name",
			limit_page_length=0,
		)
		if names and filters
		else []
	)
	return {"doctype": doctype, "names": names, "count": len(names), "open_count": len(set(open_names))}


@frappe.whitelist()
def get_open_count(doctype: str, name: str, items: list[str] | str | None = None) -> dict:
	if doctype not in TARGETS:
		frappe.throw(_("These Connections belong to Delivery Notes, Transport Loads or Vehicle Allocations."))
	doc = frappe.get_doc(doctype, name)
	require_document_permission(doc, "read")
	if isinstance(items, str):
		items = frappe.parse_json(items)
	if items is not None and (
		not isinstance(items, list) or any(not isinstance(item, str) for item in items)
	):
		frappe.throw(_("Select valid Connection types."))
	allowed = {
		item
		for group in doc.meta.get_dashboard_data().get("transactions", [])
		for item in group.get("items", [])
	}
	selected = allowed if items is None else allowed.intersection(items)
	resolved = selected.intersection(TARGETS[doctype])
	# Do not run the standard single-field count for these many-to-many links.
	result = standard_open_count(doctype, name, items=sorted(selected - resolved))
	if not resolved:
		return result
	counts = result.get("count")
	if not isinstance(counts, dict):
		return result
	relationships = _relationships(doc)
	for target in sorted(resolved):
		for group in ("external_links_found", "internal_links_found"):
			counts[group] = [row for row in counts.get(group, []) if row.get("doctype") != target]
		# Explicit names make badge clicks open precisely these documents. An empty
		# internal-link result cannot accidentally open an unfiltered document list.
		counts["internal_links_found"].append(_badge(target, relationships.get(target, set()), doc.company))
	return result
