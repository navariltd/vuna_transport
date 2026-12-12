"""Permission-aware source pickers exclude exhausted sources, not partial returns."""

import frappe
from frappe import _
from frappe.utils import cint, flt

from vuna_transport.services.execution.return_source_items_service import _available_items
from vuna_transport.services.shared.security_service import (
	require_company_access,
	require_doctype_permission,
	require_document_permission,
)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_return_source_query(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None = None,
) -> list:
	if doctype not in ("Delivery Note", "Sales Invoice", "Stock Entry"):
		return []
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	company, customer, warehouse = filters.get("company"), filters.get("customer"), filters.get("warehouse")
	depot = doctype == "Stock Entry"
	if not company or (not warehouse if depot else not customer):
		return []
	require_doctype_permission(doctype, "read")
	require_company_access(company)
	name_filter = filters.get("name")
	excluded = filters.get("exclude_documents") or (
		name_filter[1]
		if isinstance(name_filter, list) and len(name_filter) == 2 and name_filter[0] == "not in"
		else []
	)
	if not isinstance(excluded, list) or any(not isinstance(name, str) for name in excluded):
		frappe.throw(_("Excluded source documents must be a list of document names."))
	request = frappe._dict(
		name=None,
		company=company,
		customer=customer,
		return_context="Depot" if depot else "Customer",
		source_warehouse=warehouse,
		is_new=lambda: True,
	)
	if name := filters.get("return_request"):
		stored = frappe.get_doc("Return Request", name)
		require_document_permission(stored, "read")
		if stored.docstatus != 0 or stored.company != company:
			return []
		# Use current filter context when a draft's customer/depot was just changed;
		# exclude only its own reservations, never trust a client's claimed quantities.
		request.name, request.is_new = stored.name, lambda: False
	if depot:
		location = frappe.get_doc("Warehouse", warehouse)
		require_document_permission(location, "read")
		if (
			location.company != company
			or location.disabled
			or location.is_group
			or location.warehouse_type == "Transit"
		):
			return []
	conditions = {"company": company, "docstatus": 1}
	conditions.update({"add_to_transit": 0} if depot else {"customer": customer, "is_return": 0})
	if excluded:
		conditions["name"] = ["not in", excluded]
	# Permission filtering and name search are performed before quantity checks.
	# Apply user pagination AFTER filtering exhausted sources so pages do not vanish.
	conditions_list = [
		[key, *value] if isinstance(value, list) else [key, "=", value] for key, value in conditions.items()
	]
	conditions_list.append(["name", "like", f"%{txt}%"])
	first, length = max(cint(start), 0), min(max(cint(page_len), 1), 100)
	result, offset = [], 0
	while len(result) < first + length:
		candidates = frappe.get_list(
			doctype,
			filters=conditions_list,
			pluck="name",
			order_by="posting_date desc, name desc",
			limit_start=offset,
			limit_page_length=25,
		)
		if not candidates:
			break
		for name in candidates:
			source = frappe.get_doc(doctype, name)
			if depot and not any(
				row.get("t_warehouse") == warehouse and flt(row.get("transfer_qty")) > 0
				for row in source.items
			):
				continue
			previous_mute = frappe.flags.mute_messages
			frappe.flags.mute_messages = True
			try:
				available = next(iter(_available_items(request, source)), None) is not None
			except (frappe.ValidationError, frappe.PermissionError):
				# An invoice without usable/readable delivery stock is not a source.
				continue
			finally:
				frappe.flags.mute_messages = previous_mute
			if available:
				result.append([name])
				if len(result) >= first + length:
					break
		offset += len(candidates)
	return result[first : first + length]
