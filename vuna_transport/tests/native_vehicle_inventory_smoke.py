"""Real stock-ledger exercise. The caller MUST roll back the entire transaction."""

import frappe
from frappe.utils import add_days, today

from vuna_transport.services.execution.vehicle_inventory_service import (
	FIELD,
	TARGET_FIELD,
	vehicle_stock_balance,
)


def exercise(company, parent_warehouse, use_default=False):
	token = frappe.generate_hash(length=8)
	warehouse = frappe.get_doc(
		{
			"doctype": "Warehouse",
			"company": company,
			"warehouse_name": "Vehicle stock rollback " + token,
			"parent_warehouse": parent_warehouse,
			"warehouse_type": "Transit",
		}
	).insert()
	if use_default:
		from vuna_transport.services.execution.vehicle_inventory_service import validate_default_warehouse

		settings = frappe.get_single("Transport Settings")
		settings.default_transit_warehouse = warehouse.name
		validate_default_warehouse(settings)
		frappe.db.set_single_value("Transport Settings", "default_transit_warehouse", warehouse.name)
	vehicles = []
	defaults = frappe.db.get_value(
		"Vehicle",
		{
			"company": company,
			"vuna_vehicle_category": ["is", "set"],
			"vuna_body_configuration": ["is", "set"],
		},
		["vuna_vehicle_category", "vuna_body_configuration"],
		as_dict=True,
	)
	for index in (1, 2):
		vehicles.append(
			frappe.get_doc(
				{
					"doctype": "Vehicle",
					"company": company,
					"license_plate": f"VDIM-{token}-{index}",
					"make": "Test",
					"model": "Test",
					"last_odometer": 1,
					"fuel_type": "Diesel",
					"uom": "Litre",
					"vuna_transport_enabled": 0,
					"vuna_vehicle_owner": "Company",
					"vuna_vehicle_category": defaults.vuna_vehicle_category,
					"vuna_body_configuration": defaults.vuna_body_configuration,
					"vuna_transit_warehouse": None if use_default else warehouse.name,
				}
			).insert()
		)
	if use_default:
		from vuna_transport.services.execution.allocation_transfer_service import (
			resolve_vehicle_transit_warehouse,
		)
		from vuna_transport.services.execution.vehicle_inventory_service import get_warehouse_vehicles

		for vehicle in vehicles:
			assert not vehicle.vuna_transit_warehouse
			assert (
				resolve_vehicle_transit_warehouse(frappe._dict(company=company, vehicle=vehicle.name))
				== warehouse.name
			)
		matches = get_warehouse_vehicles("Vehicle", "VDIM-", "name", 0, 100, {"warehouse": warehouse.name})
		assert {vehicle.name for vehicle in vehicles}.issubset({row[0] for row in matches})
	item = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": "VDIM-" + token,
			"item_name": "Vehicle custody rollback " + token,
			"stock_uom": "Pcs",
			"item_group": frappe.db.get_value("Item", "F61", "item_group"),
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 0,
		}
	).insert()
	batch = frappe.get_doc(
		{
			"doctype": "Batch",
			"batch_id": "VDIM-" + token,
			"item": item.name,
			"manufacturing_date": today(),
			"expiry_date": add_days(today(), 30),
		}
	).insert()

	def entry(kind, quantity, source=None, target=None):
		doc = frappe.get_doc(
			{"doctype": "Stock Entry", "company": company, "purpose": kind, "stock_entry_type": kind}
		)
		doc.append(
			"items",
			{
				"item_code": item.name,
				"qty": quantity,
				"uom": "Pcs",
				"stock_uom": "Pcs",
				"conversion_factor": 1,
				"s_warehouse": warehouse.name if source else None,
				"t_warehouse": warehouse.name if target else None,
				FIELD: source,
				TARGET_FIELD: target,
				"basic_rate": 1,
				"use_serial_batch_fields": 1,
				"batch_no": batch.name,
			},
		)
		doc.insert()
		doc.submit()
		return doc

	entry("Material Receipt", 5, target=vehicles[0].name)
	entry("Material Receipt", 20, target=vehicles[1].name)
	if use_default:
		settings = frappe.get_single("Transport Settings")
		settings.default_transit_warehouse = None
		try:
			validate_default_warehouse(settings)
		except frappe.ValidationError as error:
			assert "remaining stock" in str(error)
		else:
			raise AssertionError("Default warehouse was cleared while inherited vehicle stock remained")
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[0].name, batch=batch.name) == 5
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[1].name, batch=batch.name) == 20
	frappe.db.savepoint("oversell_vehicle_fixture")
	try:
		entry("Material Issue", 6, source=vehicles[0].name)
	except frappe.ValidationError:
		frappe.db.rollback(save_point="oversell_vehicle_fixture")
	else:
		raise AssertionError("Vehicle A consumed Vehicle B's pooled stock")
	transfer = entry("Material Transfer", 2, source=vehicles[0].name, target=vehicles[1].name)
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[0].name, batch=batch.name) == 3
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[1].name, batch=batch.name) == 22
	assert (
		frappe.db.get_value("Bin", {"item_code": item.name, "warehouse": warehouse.name}, "actual_qty") == 25
	)
	transfer.cancel()
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[0].name, batch=batch.name) == 5
	assert vehicle_stock_balance(item.name, warehouse.name, vehicles[1].name, batch=batch.name) == 20
	return {
		"shared_warehouse": True,
		"batch_stock_isolated": True,
		"pooled_stock_cannot_cover_vehicle_shortage": True,
		"same_warehouse_vehicle_transfer": True,
		"cancellation_restores_both_vehicle_balances": True,
	}
