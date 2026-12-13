frappe.ui.form.on("Transport Handover", {
	setup(frm) {
		frm.set_query("hub_warehouse", () => ({
			filters: { company: frm.doc.company, disabled: 0, is_group: 0 },
		}));
	},
	refresh(frm) {
		frm.ignore_doctypes_on_cancel_all = [
			"Delivery Trip",
			"Delivery Note",
			"Vehicle Allocation",
			"Serial and Batch Bundle",
		];
		frm.fields_dict.items.grid.cannot_add_rows = true;
		frm.fields_dict.items.grid.cannot_delete_rows = true;
		if (frm.doc.docstatus !== 1) return;
		frappe
			.call({
				method: "vuna_transport.services.execution.transport_handover_service.get_handover_context",
				args: { handover: frm.doc.name },
			})
			.then(({ message }) => {
				if (
					message.available_notes.length &&
					frappe.model.can_create("Vehicle Allocation")
				) {
					frm.add_custom_button(
						__("Onward Vehicle Allocation"),
						async () => {
							const { message: allocation } = await frappe.call({
								method: "vuna_transport.services.execution.transport_handover_service.make_allocation",
								args: { handover: frm.doc.name },
								freeze: true,
							});
							const doc = frappe.model.sync(allocation)[0];
							frappe.set_route("Form", doc.doctype, doc.name);
						},
						__("Create")
					);
				}
				if (message.held_notes.length) {
					frm.dashboard.set_headline_alert(
						__(
							"Delivery Notes with quantity differences are held from onward dispatch."
						),
						"orange"
					);
					if (!frm.perm.some((p) => p.write)) return;
					frm.add_custom_button(
						__("Reconcile Missing Goods"),
						() => {
							frappe.prompt(
								[
									{
										fieldname: "delivery_note",
										label: __("Delivery Note"),
										fieldtype: "Select",
										options: message.held_notes,
										reqd: 1,
									},
									{
										fieldname: "explanation",
										label: __("How were the missing goods reconciled?"),
										fieldtype: "Small Text",
										reqd: 1,
									},
								],
								(values) =>
									frappe.confirm(
										__(
											"Confirm that all original goods for this Delivery Note are now present at the hub?"
										),
										async () => {
											await frappe.call({
												method: "vuna_transport.services.execution.transport_handover_service.resolve_discrepancy",
												args: { handover: frm.doc.name, ...values },
												freeze: true,
											});
											frm.reload_doc();
										}
									),
								__("Reconcile Missing Goods"),
								__("Confirm Receipt")
							);
						},
						__("Actions")
					);
				}
			});
	},
});
