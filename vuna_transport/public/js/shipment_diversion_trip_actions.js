frappe.provide("vuna_transport.diversion");

vuna_transport.diversion.add_trip_actions = async function (frm) {
	const version = (frm._diversion_trip_action_version || 0) + 1;
	frm._diversion_trip_action_version = version;
	for (const label of frm._diversion_trip_buttons || [])
		frm.remove_custom_button(label, __("Actions"));
	frm._diversion_trip_buttons = [];
	const { doctype, name, docstatus, vuna_shipment_diversion: diversion_name } = frm.doc;
	const customer = doctype === "Delivery Note" && !frm.doc.is_return;
	const depot =
		doctype === "Stock Entry" &&
		frm.doc.purpose === "Material Transfer" &&
		!frm.doc.add_to_transit &&
		!frm.doc.outgoing_stock_entry;
	if (
		frm.is_new() ||
		!diversion_name ||
		docstatus === 2 ||
		(!customer && !depot) ||
		!frappe.model.can_read("Shipment Diversion") ||
		!frappe.model.can_read("Delivery Trip")
	)
		return;
	const current = () =>
		frm._diversion_trip_action_version === version &&
		frm.doc.doctype === doctype &&
		frm.doc.name === name &&
		frm.doc.docstatus === docstatus &&
		frm.doc.vuna_shipment_diversion === diversion_name;
	const diversion = await frappe.db.get_doc("Shipment Diversion", diversion_name);
	if (
		!current() ||
		diversion.docstatus !== 1 ||
		diversion.destination_type !== (customer ? "Customer" : "Depot") ||
		diversion[customer ? "onward_delivery_note" : "stock_entry"] !== name
	)
		return;
	const add_button = (label, action) => {
		frm.add_custom_button(label, action, __("Actions"));
		frm._diversion_trip_buttons.push(label);
	};
	if (diversion.execution_task) {
		add_button(__("View Delivery Trip"), () =>
			frappe.set_route("Form", "Delivery Trip", diversion.delivery_trip)
		);
		return;
	}
	if (
		(customer && docstatus !== 1) ||
		(depot && docstatus !== 0) ||
		["Completed", "Needs Review", "Cancelled"].includes(diversion.status) ||
		!frappe.model.can_write("Shipment Diversion") ||
		!frappe.model.can_write("Delivery Trip")
	)
		return;
	const { message: trip } = await frappe.db.get_value("Delivery Trip", diversion.delivery_trip, [
		"name",
		"status",
		"vuna_actual_completion",
	]);
	if (!current() || !trip || trip.status === "Cancelled") return;
	const execute = async (method) => {
		if (!current() || frm._diversion_trip_action_busy) return;
		if (frm.is_dirty())
			return frappe.msgprint(__("Save your changes before assigning the trip."));
		frm._diversion_trip_action_busy = true;
		try {
			await frappe.call({
				method: `vuna_transport.services.execution.shipment_diversion_execution.${method}`,
				args: { shipment_diversion: diversion_name },
				type: "POST",
				freeze: true,
			});
			if (!current()) return;
			if (method === "resume_original_trip") {
				await vuna_transport.diversion.add_trip_actions(frm);
			} else {
				frappe.set_route("Form", "Delivery Trip", trip.name);
			}
		} finally {
			frm._diversion_trip_action_busy = false;
		}
	};
	if (trip.status === "Completed" || trip.vuna_actual_completion) {
		add_button(__("Resume Original Trip"), () =>
			frappe.confirm(
				__(
					"Resume the original trip for these goods? Vehicle and driver availability will be checked."
				),
				() => execute("resume_original_trip")
			)
		);
	} else {
		add_button(__("Assign to Delivery Trip"), () => execute("add_diversion_to_trip"));
	}
};
