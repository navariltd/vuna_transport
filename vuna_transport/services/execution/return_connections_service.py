"""Return Request Connections, including disposition vouchers shared by requests."""

import frappe
from frappe import _
from frappe.desk.notifications import get_filters_for
from frappe.desk.notifications import get_open_count as standard_open_count

from vuna_transport.services.shared.security_service import require_document_permission


def _stock_entries(request):
	if not frappe.has_permission("Stock Entry", "read"):
		return []
	# Existing receipt/pickup vouchers keep their header-level backlink.
	names = set(
		frappe.get_all(
			"Stock Entry",
			filters={"vuna_return_request": request.name, "company": request.company},
			pluck="name",
		)
	)
	# Historical inspections used a single forward link rather than detail lineage.
	names.update(
		frappe.get_all(
			"Return Inspection",
			filters={"return_request": request.name, "company": request.company},
			pluck="stock_entry",
		)
	)
	entry = frappe.qb.DocType("Stock Entry")
	item = frappe.qb.DocType("Stock Entry Detail")
	inspection = frappe.qb.DocType("Return Inspection")
	names.update(
		frappe.qb.from_(entry)
		.join(item)
		.on((item.parent == entry.name) & (item.parenttype == "Stock Entry"))
		.join(inspection)
		.on(inspection.name == item.vuna_return_inspection)
		.select(entry.name)
		.distinct()
		.where(
			(inspection.return_request == request.name)
			& (inspection.company == request.company)
			& (entry.company == request.company)
		)
		.run(pluck=True)
	)
	names.discard(None)
	names.discard("")
	if not names:
		return []
	# Apply company, user permissions and list permission conditions before exposing names.
	rows = frappe.get_list(
		"Stock Entry",
		filters={"name": ["in", sorted(names)], "company": request.company},
		fields=["name"],
		order_by="name",
		limit_page_length=0,
	)
	return [row.name for row in rows if frappe.has_permission("Stock Entry", "read", doc=row.name)]


@frappe.whitelist()
def get_open_count(doctype: str, name: str, items: list[str] | str | None = None) -> dict:
	"""Use Frappe's normal dashboard; resolve only Stock Entry's many-to-many links."""
	if doctype != "Return Request":
		frappe.throw(_("These Connections belong to Return Request only."))
	request = frappe.get_doc("Return Request", name)
	require_document_permission(request, "read")
	allowed = {
		item
		for group in request.meta.get_dashboard_data().get("transactions", [])
		for item in group.get("items", [])
	}
	if isinstance(items, str):
		items = frappe.parse_json(items)
	if items is not None and (
		not isinstance(items, list) or any(not isinstance(item, str) for item in items)
	):
		frappe.throw(_("Select valid Connection types."))
	selected = sorted(allowed if items is None else allowed.intersection(items))
	result = standard_open_count(doctype, name, items=selected)
	if "Stock Entry" not in selected or not isinstance(result.get("count"), dict):
		return result
	names = _stock_entries(request)
	open_filters = get_filters_for("Stock Entry")
	open_count = (
		len(
			frappe.get_list(
				"Stock Entry",
				filters={**open_filters, "name": ["in", names], "company": request.company},
				pluck="name",
				limit_page_length=0,
			)
		)
		if names and open_filters
		else 0
	)
	counts = result["count"]
	for group in ("external_links_found", "internal_links_found"):
		counts[group] = [row for row in counts.get(group, []) if row.get("doctype") != "Stock Entry"]
	# Frappe routes internal link badges by these explicit, deduplicated names,
	# not by the old single-request header filter. An empty list opens nothing.
	counts["internal_links_found"].append(
		{"doctype": "Stock Entry", "names": names, "count": len(names), "open_count": open_count}
	)
	return result
