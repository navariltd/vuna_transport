frappe.provide("vuna_transport.return_receipts");

(() => {
	const service = "vuna_transport.services.execution.return_receipt_outcome_service";
	const escape = frappe.utils.escape_html;

	async function call(method, args, mutate = false) {
		return (
			await frappe.call({
				method: `${service}.${method}`,
				args,
				type: mutate ? "POST" : "GET",
				freeze: mutate,
			})
		).message;
	}

	function clean(frm) {
		if (!frm.is_dirty()) return true;
		frappe.msgprint(__("Save the Return Request first."));
		return false;
	}

	async function submit(dialog, frm, method, values) {
		if (dialog._saving) return;
		dialog._saving = true;
		dialog.disable_primary_action();
		try {
			await call(method, { return_request: frm.doc.name, ...values }, true);
			dialog.hide();
			await frm.reload_doc();
		} finally {
			dialog._saving = false;
			dialog.enable_primary_action();
		}
	}

	vuna_transport.return_receipts.record = async (frm) => {
		if (!clean(frm)) return;
		const context = await call("get_receipt_outcome_context", {
			return_request: frm.doc.name,
		});
		const items = context.items.filter((item) => item.undecided_qty > 0.000001);
		if (!items.length)
			return frappe.msgprint(
				__(
					"All items have receipt decisions. Review an existing refusal to receive it again."
				)
			);
		const request_id = frappe.utils.get_random(32);
		const dialog = new frappe.ui.Dialog({
			title: __("Record Receipt Outcomes"),
			size: "extra-large",
			fields: [
				{
					fieldtype: "Link",
					fieldname: "warehouse",
					label: __("Return Warehouse"),
					options: "Warehouse",
					read_only: 1,
					default: context.warehouse,
				},
				{
					fieldtype: "Table",
					fieldname: "items",
					label: __("Receipt Items"),
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: items.map((item) => ({
						return_request_item: item.name,
						item_code: item.item_code,
						item_name: item.item_name || item.item_code,
						source_document: item.source_document,
						uom: item.uom,
						awaiting_decision: item.undecided_qty,
						received_qty: item.undecided_qty,
						refused_qty: 0,
					})),
					fields: [
						{
							fieldtype: "Data",
							fieldname: "return_request_item",
							hidden: 1,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "item_code",
							label: __("Item Code"),
							options: "Item",
							read_only: 1,
						},
						{
							fieldtype: "Data",
							fieldname: "item_name",
							label: __("Item"),
							read_only: 1,
							in_list_view: 1,
							columns: 3,
						},
						{
							fieldtype: "Data",
							fieldname: "source_document",
							label: __("Source Document"),
							read_only: 1,
							in_list_view: 1,
							columns: 2,
						},
						{
							fieldtype: "Link",
							fieldname: "uom",
							label: __("UOM"),
							options: "UOM",
							read_only: 1,
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldtype: "Float",
							fieldname: "awaiting_decision",
							label: __("Awaiting Decision"),
							read_only: 1,
							in_list_view: 1,
							columns: 2,
						},
						{
							fieldtype: "Float",
							fieldname: "received_qty",
							label: __("Received"),
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldtype: "Float",
							fieldname: "refused_qty",
							label: __("Refused"),
							in_list_view: 1,
							columns: 1,
						},
						{
							fieldtype: "Section Break",
							label: __("Refusal Details"),
							depends_on: "eval:doc.refused_qty > 0",
						},
						{
							fieldtype: "Link",
							fieldname: "reason",
							label: __("Refusal Reason"),
							options: "Rejection Reason",
							get_query: () => ({ filters: { disabled: 0 } }),
							mandatory_depends_on: "eval:doc.refused_qty > 0",
						},
						{
							fieldtype: "Select",
							fieldname: "custody",
							label: __("Refused Goods Held By"),
							options: "\nVehicle\nCustomer\nOther",
							mandatory_depends_on: "eval:doc.refused_qty > 0",
						},
						{ fieldtype: "Column Break" },
						{
							fieldtype: "Link",
							fieldname: "vehicle",
							label: __("Vehicle"),
							options: "Vehicle",
							depends_on: "eval:doc.custody == 'Vehicle'",
							mandatory_depends_on:
								"eval:doc.refused_qty > 0 && doc.custody == 'Vehicle'",
						},
						{
							fieldtype: "Data",
							fieldname: "custodian",
							label: __("Responsible Person / Location"),
							mandatory_depends_on: "eval:doc.refused_qty > 0",
						},
						{ fieldtype: "Section Break" },
						{ fieldtype: "Small Text", fieldname: "remarks", label: __("Notes") },
					],
				},
				{
					fieldtype: "HTML",
					options:
						'<p class="text-muted small">' +
						__(
							"Expand refused rows to enter their reason and custody. Leave both quantities at zero to decide an item later."
						) +
						"</p>",
				},
			],
			primary_action_label: __("Record Outcomes"),
			primary_action(values) {
				const rows = values.items || [];
				const decisions = [];
				const identities = new Map(items.map((item) => [item.name, item]));
				for (let index = 0; index < rows.length; index++) {
					const row = rows[index];
					const item = identities.get(row.return_request_item);
					const received_qty = Number(row.received_qty || 0);
					const refused_qty = Number(row.refused_qty || 0);
					if (
						!item ||
						!Number.isFinite(received_qty) ||
						!Number.isFinite(refused_qty) ||
						received_qty < 0 ||
						refused_qty < 0 ||
						received_qty + refused_qty > item.undecided_qty + 0.000001
					) {
						frappe.msgprint(
							__(
								"Row {0}: quantities must be non-negative and cannot exceed the quantity awaiting a decision.",
								[index + 1]
							)
						);
						return;
					}
					if (!received_qty && !refused_qty) continue;
					if (
						refused_qty &&
						(!row.reason ||
							!row.custody ||
							!row.custodian?.trim() ||
							(row.custody === "Vehicle" && !row.vehicle))
					) {
						frappe.msgprint(
							__(
								"Row {0}: expand the row and enter the refusal reason and who holds the goods.",
								[index + 1]
							)
						);
						return;
					}
					decisions.push({
						return_request_item: item.name,
						received_qty,
						refused_qty,
						reason: row.reason,
						custody: row.custody,
						vehicle: row.vehicle,
						custodian: row.custodian,
						remarks: row.remarks,
					});
				}
				if (!decisions.length)
					return frappe.msgprint(
						__("Enter a received or refused quantity for at least one item.")
					);
				return submit(dialog, frm, "record_receipt_outcomes", {
					items: JSON.stringify(decisions),
					request_id,
				});
			},
		});
		dialog.show();
	};

	vuna_transport.return_receipts.review = async (frm) => {
		if (!clean(frm)) return;
		const availability = frm.doc.__onload?.return_actions?.review_outcomes;
		const rows = (frm.doc.receipt_outcomes || []).filter(
			(row) =>
				row.status !== "Cancelled" && (!availability || availability[row.name]?.length)
		);
		if (!rows.length) return frappe.msgprint(__("There are no active receipt outcomes."));
		const action_options = [
			{ value: "Return Declined", label: __("Decline Return — No Stock or Credit") },
			{ value: "Re-presented for Receipt", label: __("Re-present Goods for Receipt") },
			{ value: "Cancel", label: __("Cancel Incorrect Outcome") },
		];
		const dialog = new frappe.ui.Dialog({
			title: __("Review Receipt Outcome"),
			fields: [
				{
					fieldtype: "Select",
					fieldname: "outcome",
					label: __("Receipt Outcome"),
					reqd: 1,
					options: rows.map((row) => ({
						value: row.name,
						label: __("{0}: {1} received, {2} refused ({3})", [
							row.item_code,
							row.received_qty,
							row.refused_qty,
							row.uom,
						]),
					})),
					onchange() {
						const row = rows.find((row) => row.name === dialog.get_value("outcome"));
						if (availability && row) {
							const allowed = availability[row.name] || [];
							const options = action_options.filter((option) =>
								allowed.includes(option.value)
							);
							dialog.set_df_property("action", "options", options);
							dialog.set_value("action", options[0]?.value || "");
						}
						dialog.fields_dict.summary.$wrapper.html(
							row
								? `<p class="text-muted small">${escape(
										[row.reason, row.custody, row.custodian, row.resolution]
											.filter(Boolean)
											.join(" · ")
								  )}</p>`
								: ""
						);
					},
				},
				{ fieldtype: "HTML", fieldname: "summary" },
				{
					fieldtype: "Select",
					fieldname: "action",
					label: __("Action"),
					reqd: 1,
					options: availability
						? action_options.filter((option) =>
								availability[rows[0].name].includes(option.value)
						  )
						: action_options,
				},
				{
					fieldtype: "Select",
					fieldname: "custody",
					label: __("Final Custody"),
					options: "\nCustomer\nOther",
					depends_on: "eval:doc.action == 'Return Declined'",
					mandatory_depends_on: "eval:doc.action == 'Return Declined'",
				},
				{
					fieldtype: "Data",
					fieldname: "custodian",
					label: __("Responsible Person / Location"),
					depends_on: "eval:doc.action == 'Return Declined'",
					mandatory_depends_on: "eval:doc.action == 'Return Declined'",
				},
				{
					fieldtype: "Check",
					fieldname: "custody_confirmed",
					label: __("Goods Are With the Final Custodian, Not on the Vehicle"),
					depends_on: "eval:doc.action == 'Return Declined'",
				},
				{
					fieldtype: "Small Text",
					fieldname: "remarks",
					label: __("Reason for Review"),
					reqd: 1,
				},
			],
			primary_action_label: __("Save Review"),
			primary_action: (values) => submit(dialog, frm, "review_receipt_outcome", values),
		});
		dialog.show();
		await dialog.set_value("outcome", rows[0].name);
	};
})();
