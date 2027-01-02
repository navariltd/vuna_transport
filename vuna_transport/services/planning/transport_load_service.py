"""Requested-UOM allocation, reconciled internally in Stock UOM."""

import math

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from vuna_transport.services.demand.transport_demand_service import build_source_legs
from vuna_transport.services.planning.load_validation_service import validate_transport_compatibility_groups
from vuna_transport.services.shared.security_service import require_company_access, require_doctype_permission


def is_demand_load(load):
	# Native customer demands use standard customer delivery execution, never
	# warehouse-transfer tasks or Add/End Transit posting.
	if getattr(load, "movement_type", None) == "Customer Delivery":
		return False
	return any(
		getattr(row, "transport_demand", None) and not getattr(row, "delivery_order", None)
		for row in load.delivery_orders
	)


def demand_origin_matches_load(demand, load):
	"""MR source is a preference; other demands retain their custody origin."""
	return (
		demand.source_document_type == "Material Request"
		or not load.source_warehouse
		or not demand.source_warehouse
		or demand.source_warehouse == load.source_warehouse
	)


def get_committed_quantities(item_names, exclude_load=None):
	if not item_names:
		return {}
	committed = dict(
		frappe.db.sql(
			"""select li.transport_demand_item, sum(coalesce(nullif(li.allocated_stock_qty, 0),
		li.allocated_quantity * di.conversion_factor))
		from `tabTransport Load Item` li join `tabTransport Load` l on l.name = li.parent
		join `tabTransport Demand Item` di on di.name = li.transport_demand_item
		where li.parenttype = 'Transport Load' and l.docstatus in (0, 1)
		and li.transport_demand_item in %(items)s and li.parent != %(exclude)s
		group by li.transport_demand_item""",
			{"items": tuple(item_names), "exclude": exclude_load or ""},
		)
	)
	from vuna_transport.services.demand.depot_return_demand_service import unpicked_releases

	for name, released in unpicked_releases(exclude_load).items():
		if name in committed:
			committed[name] = max(flt(committed[name]) - flt(released), 0)
	return committed


def get_posted_transfer_quantities(item_names, exclude_load=None):
	"""Posted stock already reduces MR outstanding; do not subtract it twice."""
	if not item_names:
		return {}
	return dict(
		frappe.db.sql(
			"""select li.transport_demand_item, sum(sed.transfer_qty)
		from `tabStock Entry Detail` sed join `tabStock Entry` se on se.name = sed.parent
		left join `tabTransport Trip Task Item` ti on ti.name = sed.vuna_transport_task_item
		join `tabTransport Load Item` li on li.name = coalesce(nullif(sed.vuna_transport_load_item, ''), ti.load_item)
		where se.docstatus = 1 and se.add_to_transit = 1
		and li.transport_demand_item in %(items)s and li.parent != %(exclude)s
		group by li.transport_demand_item""",
			{"items": tuple(item_names), "exclude": exclude_load or ""},
		)
	)


def available_stock_quantity(snapshot, live, committed, posted=0):
	return max(min(flt(snapshot) - flt(committed), flt(live) - max(flt(committed) - flt(posted), 0)), 0)


def validate_demand_allocations(load):
	"""Lock parent demands first so concurrent loads cannot over-reserve rows."""
	if not load.source_warehouse and load.docstatus == 1 and load.get("movement_type") != "Supplier Pickup":
		frappe.throw(_("Select a Source Warehouse before submitting this Transport Load."))
	if load.source_warehouse:
		warehouse = frappe.get_doc("Warehouse", load.source_warehouse)
		warehouse.check_permission("read")
		if warehouse.company != load.company or warehouse.is_group or warehouse.disabled:
			frappe.throw(_("The loading warehouse must be active, non-group and in the load's company."))
	names = sorted(
		{row.get("transport_demand") for row in load.delivery_orders if row.get("transport_demand")}
	)
	if not names or any(not row.get("transport_demand") for row in load.delivery_orders):
		frappe.throw(_("Every load row must reference a Transport Demand item."))
	# Native customer planning uses SO -> demand lock order, matching source
	# generation/quantity refresh. Do not take the generic demand lock first.
	kinds = frappe.get_all(
		"Transport Demand",
		filters={"name": ["in", names]},
		fields=["name", "movement_type", "source_document_type"],
	)
	if load.get("movement_type") == "Supplier Pickup" or any(
		d.movement_type == "Supplier Pickup" for d in kinds
	):
		from vuna_transport.services.planning.supplier_load_service import validate_supplier_allocations

		return validate_supplier_allocations(load)
	if len(kinds) == len(names) and all(
		d.movement_type == "Customer Delivery" and d.source_document_type == "Sales Order" for d in kinds
	):
		from vuna_transport.services.planning.customer_demand_load_service import (
			validate_customer_allocations,
		)

		return validate_customer_allocations(load)
	frappe.db.sql(
		"select name from `tabTransport Demand` where name in %(names)s order by name for update",
		{"names": tuple(names)},
	)
	demands = {name: frappe.get_doc("Transport Demand", name) for name in names}
	if all(d.movement_type == "Customer Delivery" for d in demands.values()):
		from vuna_transport.services.planning.customer_demand_load_service import (
			validate_customer_allocations,
		)

		return validate_customer_allocations(load)
	if any(d.movement_type == "Customer Delivery" for d in demands.values()):
		frappe.throw(
			_(
				"Keep customer deliveries and warehouse transfers in separate loads; they may share an allocation."
			)
		)
	load.movement_type = "Warehouse Transfer"
	return_sources = {d.source_document_type == "Return Request" for d in demands.values()}
	if len(return_sources) > 1:
		frappe.throw(
			_(
				"Keep depot return pickups and outbound transfers in separate loads. They may share a Vehicle Allocation."
			)
		)
	committed = get_committed_quantities(
		[row.transport_demand_item for row in load.delivery_orders], load.name
	)
	posted = get_posted_transfer_quantities(
		[row.transport_demand_item for row in load.delivery_orders], load.name
	)
	seen = set()
	stops = set()
	for row in load.delivery_orders:
		demand = demands[row.transport_demand]
		demand.check_permission("read")
		require_company_access(demand.company)
		if demand.docstatus != 1 or demand.status in ("Cancelled", "Closed"):
			frappe.throw(_("Submit an open Transport Demand before allocating it."))
		if demand.company != load.company:
			frappe.throw(_("Transport Load demands must belong to the load's company."))
		if not demand_origin_matches_load(demand, load):
			from vuna_transport.services.planning.planning_error_messages import (
				document_context,
				planning_message,
			)

			frappe.throw(
				planning_message(
					_("The loading warehouse does not match the demand's pickup custody warehouse."),
					[
						document_context(demand),
						_("Selected warehouse: {0}. Required pickup warehouse: {1}.").format(
							load.source_warehouse or _("Not set"), demand.source_warehouse
						),
					],
					_(
						"Select the required pickup warehouse, or put demands collected from other warehouses in separate loads."
					),
				)
			)
		if load.source_warehouse and load.source_warehouse == demand.destination_warehouse:
			frappe.throw(_("Choose a loading warehouse different from the destination before bundling."))
		# Phase 2 keeps warehouse transfers isolated from customer execution.
		if demand.movement_type != "Warehouse Transfer":
			frappe.throw(_("Keep different movement types in separate Transport Loads."))
		source = frappe.get_doc(demand.source_document_type, demand.source_document)
		source.check_permission("read")
		leg = next(
			(
				leg
				for leg in build_source_legs(
					source, preserved_source_items={item.source_item for item in demand.items}
				)
				if leg["source_key"] == demand.source_key
			),
			None,
		)
		item = next((item for item in demand.items if item.name == row.transport_demand_item), None)
		live = next(
			(
				value
				for value in (leg or {}).get("items", [])
				if item and value["source_item"] == item.source_item
			),
			None,
		)
		if not item or not live:
			frappe.throw(_("The selected demand row is no longer available from its source document."))
		quantity = flt(row.allocated_quantity)
		factor = flt(item.conversion_factor)
		if not math.isfinite(factor) or factor <= 0:
			frappe.throw(_("The requested UOM requires a positive conversion factor."))
		stock_quantity = flt(quantity * factor, row.precision("allocated_stock_qty"))
		available = available_stock_quantity(
			item.stock_qty, live["stock_qty"], committed.get(item.name), posted.get(item.name)
		)
		if (
			item.name in seen
			or not math.isfinite(quantity)
			or not math.isfinite(stock_quantity)
			or quantity <= 0
			or stock_quantity <= 0
			or flt(stock_quantity - available, row.precision("allocated_stock_qty")) > 0
		):
			from vuna_transport.services.planning.planning_error_messages import (
				document_context,
				planning_message,
			)

			frappe.throw(
				planning_message(
					_("Demand item {0} is duplicated, invalid or exceeds its available quantity.").format(
						item.item_code
					),
					[
						document_context(demand),
						_("Item row {0}: selected {1} {2}; available {3} {2}.").format(
							item.name, quantity, item.transaction_uom, available / factor
						),
					],
					_(
						"Select the item once and enter a positive quantity no greater than the available amount. Refresh planning to check current balances."
					),
				)
			)
		seen.add(item.name)
		if (
			frappe.get_cached_value("UOM", item.stock_uom, "must_be_whole_number")
			and abs(stock_quantity - round(stock_quantity)) > 1e-9
		):
			frappe.throw(_("Stock UOM {0} requires a whole-number allocation.").format(item.stock_uom))
		if frappe.get_cached_value("UOM", item.transaction_uom, "must_be_whole_number") and quantity != int(
			quantity
		):
			frappe.throw(
				_("Requested UOM {0} requires a whole-number allocation.").format(item.transaction_uom)
			)
		for field in (
			"item_code",
			"stock_uom",
			"delivery_group",
			"transport_compatibility_group",
			"weight_uom",
		):
			row.set(field, item.get(field))
		row.item_name = frappe.get_cached_value("Item", item.item_code, "item_name")
		row.available_quantity = available / factor
		row.uom = item.transaction_uom
		row.conversion_factor = factor
		row.allocated_stock_qty = stock_quantity
		row.weight = flt(item.weight) * stock_quantity / flt(item.stock_qty)
		row.destination_warehouse = demand.destination_warehouse
		row.delivery_order = row.delivery_order_item = row.sales_order = row.customer = (
			row.delivery_address
		) = None
		stops.add(demand.destination_warehouse)
	validate_transport_compatibility_groups(load.delivery_orders)
	load.total_weight = sum(flt(row.weight) for row in load.delivery_orders)
	load.weight_uom = next(iter(demands.values())).items[0].weight_uom
	load.total_volume = load.total_pallets = load.total_cases = load.total_crates = 0
	load.total_stops = len(stops)
	load.minimum_payload = load.total_weight


@frappe.whitelist()
def create_transport_load_from_demands(allocations: list | str, source_warehouse: str | None = None) -> str:
	"""Create a draft from quantities expressed in the requested transaction UOM."""
	require_doctype_permission("Transport Load", "create")
	load = build_transport_load_from_demands(allocations, source_warehouse=source_warehouse)
	load.source_warehouse = None
	load.insert()
	return load.name


def build_transport_load_from_demands(allocations, vehicle_category=None, source_warehouse=None):
	"""Build an unsaved movement-specific load for preview or creation."""
	rows = frappe.parse_json(allocations) if isinstance(allocations, str) else allocations
	if not isinstance(rows, list) or not rows or len(rows) > 500:
		frappe.throw(_("Select between 1 and 500 Transport Demand items."))
	first = frappe.get_doc("Transport Demand", rows[0].get("transport_demand"))
	first.check_permission("read")
	require_company_access(first.company)
	load = frappe.new_doc("Transport Load")
	load.company = first.company
	load.movement_type = first.movement_type
	load.source_warehouse = source_warehouse or first.source_warehouse
	if first.movement_type == "Supplier Pickup":
		load.source_warehouse = None
	load.dispatch_date = first.required_date
	load.required_vehicle_category = vehicle_category
	load.status = "Proposed"
	for row in rows:
		load.append(
			"delivery_orders",
			{
				key: row.get(key)
				for key in ("transport_demand", "transport_demand_item", "allocated_quantity")
			},
		)
	return load


def planning_demand_context(demand):
	"""Presentation metadata from a demand already checked for read access."""
	return {
		"required_date": demand.required_date,
		**{
			field: demand.get(field)
			for field in (
				"source_document_type",
				"source_document",
				"delivery_method",
				"transport_zone",
				"delivery_group",
				"transport_compatibility_group",
				"transport_handling_profile",
			)
		},
	}


@frappe.whitelist()
def bundle_transport_demands(demand_names: list | str, source_warehouse: str | None = None) -> str:
	"""Bundle outstanding items from planner-selected submitted demands."""
	require_doctype_permission("Transport Load", "create")
	names = frappe.parse_json(demand_names) if isinstance(demand_names, str) else demand_names
	if not isinstance(names, list) or not names or len(names) > 100:
		frappe.throw(_("Select between 1 and 100 Transport Demands."))
	allocations = []
	for name in sorted(set(names)):
		demand = frappe.get_doc("Transport Demand", name)
		demand.check_permission("read")
		require_company_access(demand.company)
		if demand.movement_type == "Supplier Pickup":
			from vuna_transport.services.planning.supplier_load_service import available_items

			allocations.extend(available_items(demand))
			continue
		if demand.movement_type == "Customer Delivery":
			from vuna_transport.services.planning.customer_demand_load_service import get_load_items

			allocations.extend(get_load_items(demand.name))
			continue
		committed = get_committed_quantities([item.name for item in demand.items])
		for item in demand.items:
			quantity = (flt(item.stock_qty) - flt(committed.get(item.name))) / flt(item.conversion_factor)
			if quantity > 0:
				allocations.append(
					{
						"transport_demand": name,
						"transport_demand_item": item.name,
						"allocated_quantity": quantity,
					}
				)
	return create_transport_load_from_demands(allocations, source_warehouse=source_warehouse)


@frappe.whitelist()
def get_transfer_load_items(transport_demand: str, transport_load: str | None = None) -> list:
	"""Read live unallocated transfer quantities in the original requested UOM."""
	if transport_load:
		from vuna_transport.services.planning.planner_load_edit_service import editable_load

		editable_load(transport_load)
	else:
		require_doctype_permission("Transport Load", "create")
	demand = frappe.get_doc("Transport Demand", transport_demand)
	demand.check_permission("read")
	require_company_access(demand.company)
	if (
		demand.docstatus != 1
		or demand.movement_type != "Warehouse Transfer"
		or demand.status in ("Closed", "Cancelled")
		or demand.get("migration_archived")
	):
		frappe.throw(_("Select an open, submitted warehouse-transfer Transport Demand."))
	source = frappe.get_doc(demand.source_document_type, demand.source_document)
	source.check_permission("read")
	leg = next(
		(
			leg
			for leg in build_source_legs(
				source, preserved_source_items={item.source_item for item in demand.items}
			)
			if leg["source_key"] == demand.source_key
		),
		None,
	)
	live = {item["source_item"]: item["stock_qty"] for item in (leg or {}).get("items", [])}
	committed = get_committed_quantities([item.name for item in demand.items], transport_load)
	posted = get_posted_transfer_quantities([item.name for item in demand.items], transport_load)
	rows = []
	for item in demand.items:
		available = available_stock_quantity(
			item.stock_qty, live.get(item.source_item), committed.get(item.name), posted.get(item.name)
		)
		if available <= 0:
			continue
		factor = flt(item.conversion_factor)
		if not math.isfinite(factor) or factor <= 0:
			frappe.throw(_("The requested UOM requires a positive conversion factor."))
		rows.append(
			{
				"transport_demand": demand.name,
				"transport_demand_item": item.name,
				"source_warehouse": demand.source_warehouse,
				"destination_warehouse": demand.destination_warehouse,
				"required_date": demand.required_date,
				"item_code": item.item_code,
				"item_name": frappe.get_cached_value("Item", item.item_code, "item_name"),
				"available_quantity": available / factor,
				"available_stock_qty": available,
				"stock_uom": item.stock_uom,
				"allocated_quantity": available / factor,
				"uom": item.transaction_uom,
			}
		)
	return rows


@frappe.whitelist()
def get_transfer_planning_items(
	company: str,
	source_warehouse: str | None = None,
	date_from: str | None = None,
	date_to: str | None = None,
	start: int = 0,
	planning_filters: dict | str | None = None,
	transport_load: str | None = None,
) -> dict:
	"""Bounded, permission-filtered transfer pool with live Stock UOM balances."""
	require_doctype_permission("Transport Demand", "read")
	require_company_access(company)
	if transport_load:
		from vuna_transport.services.planning.planner_load_edit_service import editable_load

		editable_load(transport_load, company)
	if not company:
		frappe.throw(_("Select a company first."))
	if date_from and date_to and getdate(date_from) > getdate(date_to):
		frappe.throw(_("Required date range is invalid."))
	filters = [["company", "=", company], ["docstatus", "=", 1], ["movement_type", "=", "Warehouse Transfer"]]
	from vuna_transport.services.planning.dispatch_filter_service import (
		configured_filter_conditions,
		validate_configured_filters,
	)

	configured = validate_configured_filters(company, planning_filters, doctype="Transport Demand")
	filters += configured_filter_conditions(configured, doctype="Transport Demand")
	or_filters = (
		[
			["source_warehouse", "=", source_warehouse],
			["source_warehouse", "is", "not set"],
			["source_document_type", "=", "Material Request"],
		]
		if source_warehouse
		else None
	)
	if date_from:
		filters.append(["required_date", ">=", date_from])
	if date_to:
		filters.append(["required_date", "<=", date_to])
	demands = frappe.get_list(
		"Transport Demand",
		filters=filters,
		or_filters=or_filters,
		pluck="name",
		order_by="required_date asc, name asc",
		limit_start=max(cint(start), 0),
		limit_page_length=21,
	)
	rows = []
	for name in demands[:20]:
		demand = frappe.get_doc("Transport Demand", name)
		demand.check_permission("read")
		source = frappe.get_doc(demand.source_document_type, demand.source_document)
		source.check_permission("read")
		leg = next(
			(
				leg
				for leg in build_source_legs(
					source, preserved_source_items={item.source_item for item in demand.items}
				)
				if leg["source_key"] == demand.source_key
			),
			None,
		)
		live = {item["source_item"]: item["stock_qty"] for item in (leg or {}).get("items", [])}
		committed = get_committed_quantities([item.name for item in demand.items], transport_load)
		posted = get_posted_transfer_quantities([item.name for item in demand.items], transport_load)
		for item in demand.items:
			available = available_stock_quantity(
				item.stock_qty, live.get(item.source_item), committed.get(item.name), posted.get(item.name)
			)
			if available <= 0:
				continue
			rows.append(
				{
					"transport_demand": name,
					"transport_demand_item": item.name,
					"item_code": item.item_code,
					"item_name": frappe.get_cached_value("Item", item.item_code, "item_name"),
					**planning_demand_context(demand),
					"source_warehouse": demand.source_warehouse,
					"destination_warehouse": demand.destination_warehouse,
					"required_date": demand.required_date,
					"available_stock_qty": available,
					"stock_uom": item.stock_uom,
					"available_quantity": available / flt(item.conversion_factor),
					"uom": item.transaction_uom,
					"conversion_factor": item.conversion_factor,
					"weight": flt(item.weight) * available / flt(item.stock_qty),
					"weight_uom": item.weight_uom,
				}
			)
	visible = rows[:500]
	_add_planning_stock_snapshot(visible, company, source_warehouse)
	return {
		"items": visible,
		"next_start": max(cint(start), 0) + min(len(demands), 20),
		"has_more": len(demands) > 20,
		"truncated": len(rows) > 500,
	}


def _add_planning_stock_snapshot(rows, company, source_warehouse=None):
	"""On-hand stock is advisory, distinct from unallocated demand quantities."""
	warehouses = {source_warehouse or row["source_warehouse"] for row in rows} - {None, ""}
	for warehouse in warehouses:
		location = frappe.get_doc("Warehouse", warehouse)
		location.check_permission("read")
		if location.company != company or location.disabled or location.is_group:
			frappe.throw(_("Select an active loading warehouse in the demand company."))
	bins = (
		{
			(row.item_code, row.warehouse): flt(row.actual_qty)
			for row in frappe.get_all(
				"Bin",
				filters={
					"warehouse": ["in", sorted(warehouses)],
					"item_code": ["in", sorted({row["item_code"] for row in rows})],
				},
				fields=["item_code", "warehouse", "actual_qty"],
			)
		}
		if warehouses
		else {}
	)
	for row in rows:
		warehouse = source_warehouse or row["source_warehouse"]
		stock = bins.get((row["item_code"], warehouse), 0)
		row.update(
			stock_warehouse=warehouse,
			stock_available_quantity=stock,
			stock_availability_status=("Available" if stock >= row["available_stock_qty"] else "Insufficient")
			if warehouse
			else "Select Warehouse",
		)
