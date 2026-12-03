frappe.ui.form.on("Shipment Diversion", {
	setup(frm) {
		frm.fields_dict.items.grid.cannot_add_rows = true;
		frm.set_query("customer", () => ({
			filters: { disabled: 0, name: ["!=", frm.doc.original_customer] },
		}));
		frm.set_query("delivery_address", () =>
			!frm.doc.customer
				? { filters: { name: ["=", ""] } }
				: {
						query: "frappe.contacts.doctype.address.address.address_query",
						filters: { link_doctype: "Customer", link_name: frm.doc.customer },
				  }
		);
		frm.set_query("destination_warehouse", () => ({
			filters: {
				company: frm.doc.company,
				is_group: 0,
				disabled: 0,
				warehouse_type: ["!=", "Transit"],
			},
		}));
	},
	refresh(frm) {
		if (
			frm.doc.name &&
			!frm.doc.__islocal &&
			frm.doc.docstatus !== 2 &&
			frm.perm?.some((p) => p.write)
		) {
			const execute = (method) => {
				if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
				frappe.call({
					method: `vuna_transport.services.execution.shipment_diversion_execution.${method}`,
					args: { shipment_diversion: frm.doc.name },
					freeze: true,
					callback: () => frm.reload_doc(),
				});
			};
			if (!frm.doc.execution_task && !["Completed", "Needs Review"].includes(frm.doc.status))
				frm.add_custom_button(
					__("Resume Original Trip"),
					() =>
						frappe.confirm(
							__(
								"Resume the original trip for these goods? Vehicle and driver availability will be checked."
							),
							() => execute("resume_original_trip")
						),
					__("Actions")
				);
			if (frm.doc.docstatus === 1) {
				if (
					frm.doc.destination_type === "Depot" &&
					frm.doc.status === "Needs Review" &&
					frappe.model.can_create("Shipment Diversion")
				)
					frm.add_custom_button(
						__("Redirect Remaining Goods"),
						() => {
							if (frm.is_dirty())
								return frappe.msgprint(__("Save your changes first."));
							frappe.model.open_mapped_doc({
								method: "vuna_transport.services.execution.shipment_diversion_followup.make_followup_diversion",
								frm,
							});
						},
						__("Actions")
					);
				if (!frm.doc.execution_task)
					frm.add_custom_button(
						__("Add to Original Trip"),
						() => execute("add_diversion_to_trip"),
						__("Actions")
					);
				else
					frm.add_custom_button(
						__("Remove Trip Assignment"),
						() =>
							frappe.confirm(
								__(
									"Remove this assignment? Its stop history will be kept on the cancelled task. Stock and sales documents will not be reversed."
								),
								() => execute("remove_diversion_assignment")
							),
						__("Actions")
					);
			}
		}
		if (!frm.doc.return_request)
			return frm.set_intro(
				__("Open a submitted Return Request and choose Create → Divert Shipment."),
				"blue"
			);
		if (frm.doc.docstatus !== 2)
			frm.set_intro(
				__(
					frm.doc.previous_diversion
						? "This follow-up reuses the posted vehicle receipt. Do not create another Sales Return. Only flagged rejection reasons require review before customer redelivery."
						: "Stock documents and trip changes are not created by approval. Submit the Sales Return first; only flagged rejection reasons require item-level review before customer redelivery."
				),
				"blue"
			);
		if (frm.doc.docstatus === 1 && frm.perm?.some((permission) => permission.write)) {
			if (
				frm.doc.destination_type === "Customer" &&
				!frm.doc.onward_delivery_note &&
				!frm.doc.execution_task &&
				(!frm.doc.sales_order || frm.doc.use_existing_sales_order) &&
				frappe.model.can_read?.("Sales Order")
			) {
				frm.add_custom_button(
					__(frm.doc.sales_order ? "Change Sales Order" : "Use Existing Sales Order"),
					() => select_existing_diversion_order(frm),
					__("Actions")
				);
				if (frm.doc.use_existing_sales_order)
					frm.add_custom_button(
						__("Remove Sales Order"),
						() => {
							if (frm.is_dirty())
								return frappe.msgprint(__("Save your changes first."));
							frappe.confirm(
								__(
									"Remove this order reservation? The Sales Order itself will not change."
								),
								() =>
									frappe.call({
										method: "vuna_transport.services.execution.shipment_diversion_order_service.remove_existing_sales_order",
										type: "POST",
										args: { shipment_diversion: frm.doc.name },
										freeze: true,
										callback: () => frm.reload_doc(),
									})
							);
						},
						__("Actions")
					);
			}
			const actions = frm.doc.previous_diversion ? [] : [["Sales Return", "Delivery Note"]];
			if (frm.doc.destination_type === "Customer")
				actions.push(["Sales Order", "Sales Order"], ["Delivery Note", "Delivery Note"]);
			else actions.push(["Stock Entry", "Stock Entry"]);
			for (const [label, doctype] of actions) {
				if (!frappe.model.can_create(doctype)) continue;
				frm.add_custom_button(
					__(label),
					() => {
						if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
						frappe.call({
							method: "vuna_transport.services.execution.shipment_diversion_documents.create_diversion_document",
							args: { shipment_diversion: frm.doc.name, document_type: label },
							freeze: true,
							callback(response) {
								if (!response.message) return;
								frm.reload_doc();
								frappe.set_route(
									"Form",
									response.message.doctype,
									response.message.name
								);
							},
						});
					},
					__("Create")
				);
			}
		}
	},
	destination_type(frm) {
		if (frm.doc.destination_type === "Depot")
			frm.set_value({ customer: "", delivery_address: "" });
		else frm.set_value("destination_warehouse", "");
	},
	customer(frm) {
		frm.set_value("delivery_address", "");
	},
});

function select_existing_diversion_order(frm) {
	if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
	const snapshot = frm.doc.modified;
	const picker = new frappe.ui.Dialog({
		title: __("Use Existing Sales Order"),
		fields: [
			{
				fieldname: "sales_order",
				fieldtype: "Link",
				options: "Sales Order",
				label: __("Sales Order"),
				reqd: 1,
				default: frm.doc.sales_order,
				get_query: () => ({
					filters: {
						company: frm.doc.company,
						customer: frm.doc.customer,
						docstatus: 1,
						status: ["not in", ["Closed", "On Hold", "Cancelled"]],
					},
				}),
			},
		],
		primary_action_label: __("Get Order Items"),
		primary_action(values) {
			frappe.call({
				method: "vuna_transport.services.execution.shipment_diversion_order_service.get_existing_order_items",
				type: "GET",
				args: { shipment_diversion: frm.doc.name, sales_order: values.sales_order },
				callback(response) {
					if (frm.is_dirty() || frm.doc.modified !== snapshot)
						return frappe.msgprint(
							__("The diversion changed. Reopen the order selection.")
						);
					const items = response.message || [];
					const missing = frm.doc.items.find(
						(row) =>
							!items.some(
								(item) =>
									item.item_code === row.item_code &&
									item.stock_uom === row.stock_uom
							)
					);
					if (missing)
						return frappe.msgprint(
							__(
								"No available matching Sales Order row for {0}. Choose another order.",
								[missing.item_code]
							)
						);
					const fields = frm.doc.items.map((row, index) => {
						const matches = items.filter(
							(item) =>
								item.item_code === row.item_code &&
								item.stock_uom === row.stock_uom
						);
						return {
							fieldname: `item_${index}`,
							fieldtype: "Select",
							reqd: 1,
							label: frappe.utils.escape_html(
								`${row.item_code}${row.batch_no ? ` · ${row.batch_no}` : ""}`
							),
							description: __("Diverting {0} {1}", [row.qty, row.uom]),
							options: [
								{ value: "", label: "" },
								...matches.map((item) => ({
									value: item.name,
									label: __("Row {0}: {1} {2} available", [
										item.idx,
										item.available_qty,
										item.uom,
									]),
								})),
							],
							default: matches.some((item) => item.name === row.sales_order_item)
								? row.sales_order_item
								: matches.length === 1
								? matches[0].name
								: "",
						};
					});
					const mapping = new frappe.ui.Dialog({
						title: __("Match Diverted Items"),
						fields,
						primary_action_label: __("Use Sales Order"),
						primary_action(selected) {
							if (frm.is_dirty() || frm.doc.modified !== snapshot)
								return frappe.msgprint(
									__("The diversion changed. Reopen the order selection.")
								);
							const item_rows = Object.fromEntries(
								frm.doc.items.map((row, index) => [
									row.name,
									selected[`item_${index}`],
								])
							);
							frappe.call({
								method: "vuna_transport.services.execution.shipment_diversion_order_service.use_existing_sales_order",
								type: "POST",
								args: {
									shipment_diversion: frm.doc.name,
									sales_order: values.sales_order,
									item_rows,
								},
								freeze: true,
								callback() {
									mapping.hide();
									frm.reload_doc();
								},
							});
						},
					});
					picker.hide();
					mapping.show();
				},
			});
		},
	});
	picker.show();
}
