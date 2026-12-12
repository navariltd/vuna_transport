frappe.ui.form.on("Stock Entry", {
	setup(frm) {
		for (const [field, warehouse] of [
			["vuna_stock_vehicle", "s_warehouse"],
			["to_vuna_stock_vehicle", "t_warehouse"],
		]) {
			if (!frm.fields_dict.items?.grid?.get_field(field)) continue;
			frm.set_query(field, "items", (_doc, cdt, cdn) => ({
				query: "vuna_transport.services.execution.vehicle_inventory_service.get_warehouse_vehicles",
				filters: { warehouse: locals[cdt][cdn][warehouse] || "" },
			}));
		}
	},
	async refresh(frm) {
		if (frm.doc.vuna_inspection_transfer)
			frm.ignore_doctypes_on_cancel_all = [
				...new Set([...(frm.ignore_doctypes_on_cancel_all || []), "Return Request"]),
			];
		if (frm.doc.docstatus === 0 && frm.doc.vuna_inspection_transfer)
			frm.add_custom_button(
				__("Split Inspection Quantity"),
				() => {
					frappe
						.require("/assets/vuna_transport/js/inspection_transfers.js")
						.then(() => vuna_transport.inspection_transfers.split(frm));
				},
				__("Actions")
			);
		if (
			frm.doc.docstatus === 0 &&
			frm.doc.purpose === "Material Transfer" &&
			!frm.doc.add_to_transit &&
			!frm.doc.outgoing_stock_entry
		) {
			frm.add_custom_button(
				__("Return Inspections"),
				() => {
					frappe
						.require("/assets/vuna_transport/js/inspection_transfers.js")
						.then(() => vuna_transport.inspection_transfers.get_items(frm));
				},
				__("Get Items From")
			);
		}
		if (frm.doc.vuna_shipment_diversion)
			frappe
				.require("/assets/vuna_transport/js/shipment_diversion_trip_actions.js")
				.then(() => vuna_transport.diversion.add_trip_actions(frm));
		if (
			frm.doc.docstatus === 1 &&
			!frm.doc.add_to_transit &&
			(frm.doc.outgoing_stock_entry || frm.doc.vuna_return_request)
		) {
			const source = frm.doc.name;
			const { message: requests } = await frappe.call({
				method: "vuna_transport.services.execution.depot_return_inspection_service.get_receipt_requests",
				args: { receiving_stock_entry: source },
			});
			if (frm.doc.name === source && requests?.length)
				frm.add_custom_button(
					__("Return Inspection"),
					() => {
						const create = (request) =>
							frappe.call({
								method: "vuna_transport.services.execution.depot_return_inspection_service.create_inspection",
								args: { receiving_stock_entry: source, return_request: request },
								freeze: true,
								callback: ({ message }) => {
									if (message)
										frappe.set_route("Form", "Return Inspection", message);
								},
							});
						if (requests.length === 1) create(requests[0]);
						else
							frappe.prompt(
								{
									fieldname: "request",
									fieldtype: "Select",
									options: requests,
									reqd: 1,
									label: __("Return Request"),
								},
								({ request }) => create(request)
							);
					},
					__("Create")
				);
		}
		if (!frm.doc.vuna_return_pickup_proof) return;
		// The pickup POD is this voucher's authority and has a navigation
		// backlink to it. Cancel receiving first, then stock, then pickup POD.
		// Server guards still block active receiving proofs and stock vouchers.
		frm.ignore_doctypes_on_cancel_all = [
			...new Set([
				...(frm.ignore_doctypes_on_cancel_all || []),
				"Proof of Delivery",
				"Transport Trip Task",
			]),
		];
	},
});
