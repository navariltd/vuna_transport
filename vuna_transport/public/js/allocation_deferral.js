frappe.provide("vuna_transport.allocation_deferral");

vuna_transport.allocation_deferral = {
	async open(frm) {
		if (frm.is_dirty()) {
			frappe.msgprint(__("Save the allocation before deferring items."));
			return;
		}
		const method = "vuna_transport.services.planning.allocation_deferral_service.";
		const { message } = await frappe.call({
			method: method + "get_deferral_context",
			args: { allocation_name: frm.doc.name },
		});
		if (!message.can_defer) {
			frappe.msgprint(
				__(
					"No items can be deferred. Submitted Delivery Notes, trips, or picking work must be resolved first."
				)
			);
			return;
		}
		const dialog = new frappe.ui.Dialog({
			title: __("Defer Items"),
			size: "extra-large",
			fields: [
				{
					fieldtype: "HTML",
					options: `<p class="text-muted">${__(
						"Deferred quantities return to Dispatch Planning. Sales Order quantities remain unchanged."
					)}</p>`,
				},
				{
					fieldname: "items",
					fieldtype: "Table",
					label: __("Allocated Order Items"),
					cannot_add_rows: true,
					cannot_delete_rows: true,
					in_place_edit: true,
					data: message.rows.filter((row) => !row.blocked_reason),
					fields: [
						{ fieldname: "load_item", fieldtype: "Data", hidden: 1 },
						{
							fieldname: "customer_destination",
							fieldtype: "Data",
							label: __("Customer / Destination"),
							read_only: 1,
							in_list_view: 1,
							columns: 3,
						},
						{
							fieldname: "sales_order",
							fieldtype: "Link",
							options: "Sales Order",
							label: __("Sales Order"),
							read_only: 1,
							in_list_view: 1,
							columns: 2,
						},
						{
							fieldname: "item_code",
							fieldtype: "Link",
							options: "Item",
							label: __("Item"),
							read_only: 1,
							in_list_view: 1,
							columns: 2,
						},
						{
							fieldname: "item_name",
							fieldtype: "Data",
							label: __("Item Name"),
							read_only: 1,
						},
						{
							fieldname: "transport_load",
							fieldtype: "Link",
							options: "Transport Load",
							label: __("Transport Load"),
							read_only: 1,
						},
						{
							fieldname: "planned_qty",
							fieldtype: "Float",
							label: __("Planned"),
							read_only: 1,
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldname: "uom",
							fieldtype: "Link",
							options: "UOM",
							label: __("UOM"),
							read_only: 1,
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldname: "defer_qty",
							fieldtype: "Float",
							label: __("Defer"),
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldname: "blocked_reason",
							fieldtype: "Data",
							label: __("Unavailable Reason"),
							read_only: 1,
						},
					],
				},
				{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
			],
			primary_action_label: __("Defer Items"),
			primary_action: async (values) => {
				const selected = (dialog.fields_dict.items.df.data || []).filter(
					(row) => Number(row.defer_qty) > 0
				);
				if (!selected.length) {
					frappe.msgprint(__("Enter a quantity to defer on at least one row."));
					return;
				}
				const blocked = selected.find((row) => row.blocked_reason);
				if (blocked) {
					frappe.msgprint(blocked.blocked_reason);
					return;
				}
				const args = {
					allocation_name: frm.doc.name,
					expected_fingerprint: message.fingerprint,
					rows: selected.map((row) => ({
						load_item: row.load_item,
						defer_qty: row.defer_qty,
					})),
				};
				dialog.disable_primary_action();
				let preview;
				try {
					({ message: preview } = await frappe.call({
						method: method + "preview_deferral",
						args,
					}));
				} catch (error) {
					dialog.enable_primary_action();
					throw error;
				}
				frappe.confirm(
					__("Defer these quantities and update their linked draft Delivery Notes?") +
						(preview.deleted_notes.length
							? `<br><br>${__("Empty draft Delivery Notes will be deleted: {0}", [
									preview.deleted_notes
										.map((name) => frappe.utils.escape_html(name))
										.join(", "),
							  ])}`
							: ""),
					async () => {
						dialog.disable_primary_action();
						try {
							const { message: result } = await frappe.call({
								method: method + "defer_items",
								type: "POST",
								freeze: true,
								args: {
									...args,
									reason: values.reason,
									delete_empty_notes: preview.deleted_notes.length > 0,
								},
							});
							dialog.hide();
							await frm.reload_doc();
							frappe.show_alert({
								message: __(
									"Deferred {0} item row(s). Quantities are available for planning again.",
									[result.deferred_rows]
								),
								indicator: "green",
							});
						} finally {
							dialog.enable_primary_action();
						}
					},
					() => dialog.enable_primary_action()
				);
			},
		});
		dialog.show();
	},
};
