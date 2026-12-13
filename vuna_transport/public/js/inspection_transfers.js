frappe.provide("vuna_transport.inspection_transfers");

vuna_transport.inspection_transfers = {
	async items(inspections, result, stock_entry) {
		const { message } = await frappe.call({
			method: "vuna_transport.services.execution.inspection_transfer_service.get_transfer_items",
			args: { inspections, result, stock_entry },
			freeze: true,
		});
		if (!message?.length) frappe.msgprint(__("No unreserved inspection quantities remain."));
		return message || [];
	},

	choose_result(callback) {
		frappe.prompt(
			{
				fieldname: "result",
				fieldtype: "Select",
				label: __("Results"),
				options: ["All", "Accepted", "Rejected"],
				default: "All",
				reqd: 1,
			},
			({ result }) => callback(result),
			__("Transfer Inspected Goods"),
			__("Continue")
		);
	},

	create(frm) {
		this.choose_result(async (result) => {
			const name = frm.doc.name;
			const company = frm.doc.company;
			const items = await this.items([name], result);
			if (frm.doc.name !== name || frm.doc.company !== company) return;
			if (!items.length) return;
			frappe.new_doc(
				"Stock Entry",
				{
					company: frm.doc.company,
					stock_entry_type: "Material Transfer",
					purpose: "Material Transfer",
				},
				(doc) => {
					doc.vuna_inspection_transfer = 1;
					doc.items = [];
					items.forEach((item) =>
						Object.assign(
							frappe.model.add_child(doc, "Stock Entry Detail", "items"),
							item
						)
					);
				}
			);
		});
	},

	get_items(frm) {
		if (!frm.doc.company) return frappe.msgprint(__("Select a Company first."));
		this.choose_result((result) => {
			const selector = new frappe.ui.form.MultiSelectDialog({
				doctype: "Return Inspection",
				target: frm,
				setters: { return_request: null, customer: null },
				get_query: () => ({ filters: { docstatus: 1, company: frm.doc.company } }),
				action: async (inspections) => {
					const name = frm.doc.name;
					const company = frm.doc.company;
					const items = await this.items(
						inspections,
						result,
						frm.is_new() ? null : frm.doc.name
					);
					if (
						frm.doc.name !== name ||
						frm.doc.company !== company ||
						frm.doc.docstatus !== 0
					)
						return;
					if (!items.length) return;
					selector.dialog.hide();
					const existing = new Set(
						(frm.doc.items || []).map((row) => row.vuna_return_inspection_result)
					);
					const populated = (frm.doc.items || []).filter((row) => row.item_code);
					if (populated.some((row) => !row.vuna_return_inspection_result)) {
						return frappe.msgprint(
							__(
								"Use a separate Stock Entry for items not linked to Return Inspections."
							)
						);
					}
					if (!populated.length) frm.clear_table("items");
					let added = 0;
					for (const item of items) {
						if (existing.has(item.vuna_return_inspection_result)) continue;
						frm.add_child("items", item);
						added++;
					}
					if (!added)
						return frappe.msgprint(
							__("These inspection results are already in this Stock Entry.")
						);
					await frm.set_value("vuna_inspection_transfer", 1);
					frm.add_custom_button(
						__("Split Inspection Quantity"),
						() => this.split(frm),
						__("Actions")
					);
					frm.refresh_field("items");
					frm.dirty();
				},
			});
		});
	},

	split(frm) {
		const rows = (frm.doc.items || []).filter((row) => row.vuna_return_inspection_result);
		const dialog = new frappe.ui.Dialog({
			title: __("Split Inspection Quantity"),
			fields: [
				{
					fieldname: "row",
					fieldtype: "Select",
					label: __("Item Row"),
					reqd: 1,
					options: rows.map((row) => ({
						value: row.name,
						label: `${row.idx}: ${row.item_code} · ${row.qty} ${row.uom}`,
					})),
				},
				{ fieldname: "qty", fieldtype: "Float", label: __("Quantity to Split"), reqd: 1 },
				{
					fieldname: "warehouse",
					fieldtype: "Link",
					label: __("Target Warehouse"),
					options: "Warehouse",
					reqd: 1,
					get_query: () => ({
						filters: { company: frm.doc.company, disabled: 0, is_group: 0 },
					}),
				},
				{
					fieldname: "serial_no",
					fieldtype: "Small Text",
					label: __("Serial Numbers to Split"),
				},
			],
			primary_action_label: __("Split"),
			primary_action: async (values) => {
				const source = rows.find((row) => row.name === values.row);
				const qty = Number(values.qty);
				if (!source || !Number.isFinite(qty) || qty <= 0 || qty >= Number(source.qty))
					return frappe.msgprint(
						__(
							"Split quantity must be greater than zero and less than the row quantity."
						)
					);
				if (source.serial_and_batch_bundle)
					return frappe.msgprint(
						__(
							"Use the serial/batch fields instead of an existing bundle before splitting this row."
						)
					);
				const serials = (values.serial_no || "").split(/\s+/).filter(Boolean);
				const original = (source.serial_no || "").split(/\s+/).filter(Boolean);
				if (
					(original.length &&
						serials.length !== qty * Number(source.conversion_factor)) ||
					new Set(serials).size !== serials.length ||
					serials.some((serial) => !original.includes(serial))
				)
					return frappe.msgprint(
						__("Select the row's serial numbers for exactly the split quantity.")
					);
				const item = {};
				for (const key of [
					"item_code",
					"s_warehouse",
					"uom",
					"stock_uom",
					"conversion_factor",
					"batch_no",
					"use_serial_batch_fields",
					"vuna_return_inspection",
					"vuna_return_inspection_result",
				])
					item[key] = source[key];
				Object.assign(item, {
					qty,
					transfer_qty: qty * Number(source.conversion_factor),
					t_warehouse: values.warehouse,
					serial_no: serials.join("\n"),
				});
				await frappe.model.set_value(
					source.doctype,
					source.name,
					"qty",
					Number(source.qty) - qty
				);
				await frappe.model.set_value(
					source.doctype,
					source.name,
					"serial_no",
					original.filter((serial) => !serials.includes(serial)).join("\n")
				);
				frm.add_child("items", item);
				frm.refresh_field("items");
				frm.dirty();
				dialog.hide();
			},
		});
		dialog.show();
	},

	progress_summary(groups) {
		const escape = frappe.utils.escape_html;
		const quantity = (value) => format_number(value, null, Number.isInteger(value) ? 0 : 3);
		return `<div class="row">${groups
			.map((group) => {
				const percent =
					group.percentage === 100
						? 100
						: Math.min(99.9, Number(group.percentage.toFixed(1)));
				const label = __("{0} of {1} {2} transferred", [
					quantity(group.transferred),
					quantity(group.inspected),
					group.stock_uom,
				]);
				const pending = __("{0} {1} pending", [quantity(group.pending), group.stock_uom]);
				const reserved =
					group.reserved > 0
						? __("{0} reserved in drafts", [quantity(group.reserved)])
						: "";
				const remaining =
					group.pending > 1e-6
						? `<div class="small text-muted mt-2">${escape(pending)}${
								reserved ? ` (${escape(reserved)})` : ""
						  }</div>`
						: "";
				return `<div class="col-md-6"><div class="border rounded p-3 mb-3">
				<div class="d-flex justify-content-between align-items-center mb-2"><strong>${escape(
					group.item_code
				)}</strong><span class="text-muted">${escape(__(group.result))}</span></div>
				<div class="d-flex justify-content-between align-items-center"><span>${escape(
					label
				)}</span><strong>${percent}%</strong></div>
				<div class="progress mt-2" style="height:8px"><div class="progress-bar" role="progressbar" aria-label="${escape(
					group.item_code + " · " + __(group.result) + " · " + group.stock_uom
				)}" aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100" style="width:${
					group.percentage
				}%"></div></div>
				${remaining}</div></div>`;
			})
			.join("")}</div>`;
	},

	async progress(frm) {
		const field = frm.fields_dict.transfer_progress;
		const summary = frm.fields_dict.transfer_summary;
		if (!field && !summary) return;
		if (frm.doc.docstatus !== 1) {
			field?.$wrapper.empty();
			summary?.$wrapper.empty();
			return;
		}
		const name = frm.doc.name;
		const ticket = (frm._transfer_progress_request || 0) + 1;
		frm._transfer_progress_request = ticket;
		field?.$wrapper.empty();
		summary?.$wrapper.text(__("Loading transfer progress…"));
		let message;
		try {
			({ message } = await frappe.call({
				method: "vuna_transport.services.execution.inspection_transfer_service.get_progress",
				args: { return_inspection: name },
			}));
		} catch {
			if (
				frm.doc.name === name &&
				frm.doc.docstatus === 1 &&
				frm._transfer_progress_request === ticket
			)
				summary?.$wrapper.text(__("Could not load transfer progress. Refresh to retry."));
			return;
		}
		if (
			frm.doc.name !== name ||
			frm.doc.docstatus !== 1 ||
			frm._transfer_progress_request !== ticket ||
			!message
		)
			return;
		summary?.$wrapper.html(this.progress_summary(message.groups));
		if (!message.rows.some((row) => row.available > 0))
			frm.remove_custom_button(__("Stock Entry (Material Transfer)"), __("Create"));
		const escape = frappe.utils.escape_html;
		const headings = [
			__("Item"),
			__("Result"),
			__("Batch"),
			__("Inspected"),
			__("Transferred"),
			__("Reserved"),
			__("Pending Transfer"),
			__("UOM"),
		];
		const rows = message.rows
			.map(
				(row) =>
					`<tr>${[
						row.item_code,
						__(row.result),
						row.batch_no,
						row.inspected,
						row.transferred,
						row.reserved,
						row.pending,
						row.stock_uom,
					]
						.map((value) => `<td>${escape(String(value ?? ""))}</td>`)
						.join("")}</tr>`
			)
			.join("");
		const links = message.entries
			.map(
				(entry) =>
					`${frappe.utils.get_form_link(
						"Stock Entry",
						entry.name,
						true
					)} <span class="text-muted">${
						entry.docstatus === 1 ? __("Submitted") : __("Draft")
					}</span>`
			)
			.join("<br>");
		field?.$wrapper.html(
			`<div class="table-responsive"><table class="table table-bordered"><thead><tr>${headings
				.map((label) => `<th>${escape(label)}</th>`)
				.join("")}</tr></thead><tbody>${rows}</tbody></table></div>${links}`
		);
	},
};
