frappe.ui.form.on("Company", {
	vuna_transport_enabled(frm) {
		if (!frm.doc.vuna_transport_enabled || frm.doc.vuna_transport_demand_sources?.length)
			return;
		for (const source of [
			"Sales Order",
			"Material Request",
			"Return Request",
			"Purchase Order",
		]) {
			frm.add_child("vuna_transport_demand_sources", {
				source_document_type: source,
				creation_mode: "Manual",
				enabled: ["Sales Order", "Material Request"].includes(source) ? 1 : 0,
			});
		}
		frm.refresh_field("vuna_transport_demand_sources");
	},
	setup(frm) {
		frm.set_query("vuna_default_transit_warehouse", () => ({
			filters: {
				company: frm.doc.name,
				disabled: 0,
				is_group: 0,
				warehouse_type: "Transit",
			},
		}));
		frm.set_query("vuna_default_return_warehouse", () => ({
			filters: {
				company: frm.doc.name,
				disabled: 0,
				is_group: 0,
				warehouse_type: ["!=", "Transit"],
			},
		}));
		frm.set_query("source_document_type", "vuna_transport_demand_sources", () => ({
			query: "vuna_transport.services.demand.source_policy_service.get_supported_source_query",
		}));
	},
});
