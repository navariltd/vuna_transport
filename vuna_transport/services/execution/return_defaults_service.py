"""Company-safe defaults for new return requests; explicit choices always win."""

import frappe


def default_return_warehouse(company):
	if not company:
		return None
	from vuna_transport.services.shared.company_transport_service import RETURNS

	name = frappe.get_cached_value("Company", company, RETURNS)
	if not name:
		return None
	warehouse = frappe.db.get_value(
		"Warehouse", name, ["company", "disabled", "is_group", "warehouse_type"], as_dict=True
	)
	if (
		warehouse
		and warehouse.company == company
		and not warehouse.disabled
		and not warehouse.is_group
		and warehouse.warehouse_type != "Transit"
	):
		return name
	return None
