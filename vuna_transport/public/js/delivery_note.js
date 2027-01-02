frappe.ui.form.on("Delivery Note", {
	setup(frm) {
		frm.set_query("vuna_return_request", () => ({
			filters: {
				docstatus: 1,
				company: frm.doc.company,
				customer: frm.doc.customer,
				status: ["not in", ["Closed", "Cancelled"]],
			},
		}));
	},

	refresh(frm) {
		add_direct_load_link_action(frm);
		hide_standard_delivery_trip_action_for_allocated_load(frm);
		if (frm.doc.vuna_shipment_diversion && !frm.doc.is_return)
			frappe
				.require("/assets/vuna_transport/js/shipment_diversion_trip_actions.js")
				.then(() => vuna_transport.diversion.add_trip_actions(frm));
		if (frm.doc.is_return) {
			configure_return_quality_inspection(frm);
			add_return_inspection_action(frm);
			return;
		}
		if (frm.doc.docstatus !== 1 || !frappe.model.can_create("Return Request")) {
			return;
		}
		frm.add_custom_button(
			__("Return Request"),
			() => {
				frappe.call({
					method: "vuna_transport.services.execution.return_service.create_return_request_from_delivery_note",
					args: { delivery_note: frm.doc.name },
					freeze: true,
					callback: ({ message }) => {
						if (message) frappe.set_route("Form", "Return Request", message);
					},
				});
			},
			__("Create")
		);
	},
});

function add_direct_load_link_action(frm) {
	if (
		frm.doc.docstatus !== 0 ||
		frm.doc.is_return ||
		frm.doc.vuna_delivery_load ||
		frm.doc.vuna_shipment_diversion ||
		!frm.perm?.some((permission) => permission.write) ||
		!frappe.model.can_read("Transport Load") ||
		!frappe.model.can_read("Transport Demand") ||
		frm.is_new() ||
		!(frm.doc.items || []).some((row) => row.against_sales_order)
	)
		return;
	frm.add_custom_button(
		__("Link Transport Load"),
		() => {
			if (frm.is_dirty()) {
				frappe.msgprint(
					__("Save this Delivery Note before reviewing Transport Load matches.")
				);
				return;
			}
			frappe
				.require("/assets/vuna_transport/js/direct_delivery_note_link.js")
				.then(() => vuna_transport.direct_delivery_note_link.show(frm));
		},
		__("Actions")
	);
}

function add_return_inspection_action(frm) {
	if (
		frm.is_new() ||
		frm.doc.docstatus !== 1 ||
		!frm.doc.vuna_return_request ||
		!frappe.model.can_create("Return Inspection")
	)
		return;

	frm.add_custom_button(
		__("Return Inspection"),
		() =>
			frappe.call({
				method: "vuna_transport.services.execution.return_v2_service.create_return_inspection_from_sales_return",
				args: { sales_return: frm.doc.name },
				freeze: true,
				callback: ({ message }) => {
					if (message) frappe.set_route("Form", "Return Inspection", message);
				},
			}),
		__("Create")
	);
	frm.page.set_inner_btn_group_as_primary(__("Create"));
}

function hide_standard_delivery_trip_action_for_allocated_load(frm) {
	if (frm.doc.docstatus !== 1) return;
	const delivery_note = frm.doc.name;
	if (frm.doc.vuna_shipment_diversion) {
		// Diversions retain the approved original trip; don't offer a second trip.
		setTimeout(() => {
			if (frm.doc.name === delivery_note)
				frm.remove_custom_button(__("Delivery Trip"), __("Create"));
		}, 250);
		return;
	}
	if (!frm.doc.vuna_delivery_load) return;

	frappe.db
		.get_value("Transport Load", frm.doc.vuna_delivery_load, "active_vehicle_allocation")
		.then(({ message }) => {
			if (!message?.active_vehicle_allocation || frm.doc.name !== delivery_note) return;
			// ERPNext's Delivery Note controller can add its buttons after custom
			// form refresh handlers. Defer removal until that standard refresh work
			// has completed, while retaining the normal path for standalone notes.
			setTimeout(() => {
				if (frm.doc.name === delivery_note) {
					frm.remove_custom_button(__("Delivery Trip"), __("Create"));
				}
			}, 250);
		});
}

function configure_return_quality_inspection(frm) {
	if (frm.is_new()) return;
	frappe.db
		.get_value("Return Request", { return_stock_document: frm.doc.name, docstatus: 1 }, "name")
		.then(({ message }) => {
			if (!message?.name) return;
			if (!frm.doc.vuna_return_request) {
				frm.doc.vuna_return_request = message.name;
				frm.refresh_field("vuna_return_request");
			}
		});
}
