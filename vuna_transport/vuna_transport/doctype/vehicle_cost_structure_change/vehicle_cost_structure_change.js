// Copyright (c) 2026, Yovuna Technologies Limited and contributors

frappe.ui.form.on("Vehicle Cost Structure Change", {
	setup(frm) {
		frm.set_query("new_cost_structure", () => ({
			filters: {
				company: ["in", [frm.doc.company, "", null]],
				docstatus: 1,
				disabled: 0,
				name: ["!=", frm.doc.previous_cost_structure || ""],
			},
		}));
	},
	vehicle(frm) {
		if (!frm.doc.vehicle || !frm.is_new()) return;
		const vehicle = frm.doc.vehicle;
		frappe.db
			.get_value("Vehicle", vehicle, ["company", "vuna_transport_cost_structure"])
			.then(({ message }) => {
				if (frm.doc.vehicle !== vehicle || !message) return;
				frm.set_value({
					company: message.company,
					previous_cost_structure: message.vuna_transport_cost_structure,
					new_cost_structure: null,
				});
			});
	},
});
