// A presentation of saved server progress, not a second fulfilment calculation.
frappe.provide("vuna_transport.transport_progress");

vuna_transport.transport_progress = {
	escape(value) {
		return frappe.utils.escape_html(String(value ?? ""));
	},
	status(value) {
		const color = [
			"Delivered",
			"Fully Bundled",
			"Received",
			"Resolved",
			"Collection Complete",
			"Transferred",
		].includes(value)
			? "green"
			: [
					"Delivery Exception",
					"Partially Delivered",
					"Partially Bundled",
					"Partially Dispatched",
					"Partially Received",
					"Received with Exceptions",
			  ].includes(value)
			? "orange"
			: ["Dispatched", "In Transit", "Stock In Transit"].includes(value)
			? "blue"
			: "gray";
		return `<span class="indicator-pill ${color}">${this.escape(
			__(value || "Pending")
		)}</span>`;
	},
	metric(label, metric, width = 4) {
		if (metric.not_applicable)
			return `<div class="col-md-${width} mb-3"><div class="border rounded p-3 h-100"><div class="text-muted mb-2">${this.escape(
				label
			)}</div><div class="small text-muted">${__("Handled by diversion")}</div></div></div>`;
		const value = Number(metric.percentage);
		const percentage = Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : 0;
		return `<div class="col-md-${width} mb-3"><div class="border rounded p-3 h-100">
			<div class="text-muted mb-2">${this.escape(label)}</div>
			<div class="h3 mb-2">${format_number(
				percentage,
				null,
				Number.isInteger(percentage) ? 0 : 2
			)}%</div>
			<div class="progress mb-2" style="height:6px"><div class="progress-bar" role="progressbar"
			aria-label="${this.escape(
				label
			)}" aria-valuenow="${percentage}" aria-valuemin="0" aria-valuemax="100" style="width:${percentage}%"></div></div>
			<div class="small text-muted">${this.escape(
				metric.total_lines
					? __("{0} of {1} lines complete", [metric.complete_lines, metric.total_lines])
					: __("Awaiting stock for this stage")
			)}</div>
		</div></div>`;
	},
	quantities(rows, columns = null) {
		const specs = columns || [
			["required", "Required"],
			["bundled", "Bundled"],
			["dispatched", "Dispatched"],
			["accepted", "Accepted"],
			["rejected", "Rejected"],
			["outstanding", "Outstanding"],
		];
		const headings = [__("Item"), __("UOM"), ...specs.map(([, label]) => __(label))];
		return `<div class="table-responsive"><table class="table table-bordered" aria-label="${this.escape(
			__("Transport quantities")
		)}">
			<thead><tr>${headings
				.map((label) => `<th scope="col">${this.escape(label)}</th>`)
				.join("")}</tr></thead><tbody>
			${rows
				.map((row) => {
					const number = (value) =>
						format_number(Number(value) / Number(row.conversion_factor || 1), null, 2);
					return `<tr><th scope="row"><div>${this.escape(
						row.item_name || row.item_code
					)}</div>
				<div class="small text-muted">${this.escape(row.item_code)} · ${this.escape(
						__("Row {0}", [row.line_no])
					)}</div></th>
				<td>${this.escape(row.uom)}</td>${specs
						.map(
							([field]) =>
								`<td class="text-right">${this.escape(number(row[field]))}${
									(field === "bundled" && row.reserved > 0) ||
									(field === "transferred" && row.transfer_reserved > 0)
										? `<div class="small text-muted">${this.escape(
												__("{0} in drafts", [
													number(
														field === "transferred"
															? row.transfer_reserved
															: row.reserved
													),
												])
										  )}</div>`
										: ""
								}</td>`
						)
						.join("")}</tr>`;
				})
				.join("")}</tbody></table></div>`;
	},
	movements(rows) {
		if (!rows.length)
			return `<p class="text-muted">${__(
				"Transport documents will appear here as planning begins, subject to your access permissions."
			)}</p>`;
		return `<div class="table-responsive"><table class="table table-hover" aria-label="${this.escape(
			__("Related transport documents")
		)}">
		<thead><tr><th scope="col">${__("Type")}</th><th scope="col">${__(
			"Document"
		)}</th><th scope="col">${__("Status")}</th></tr></thead>
		<tbody>${rows
			.map(
				(row) => `<tr><td>${this.escape(__(row.doctype))}</td>
		<td><a href="${this.escape(frappe.utils.get_form_link(row.doctype, row.name))}">${this.escape(
					row.name
				)}</a></td>
		<td>${this.status(row.status)}</td></tr>`
			)
			.join("")}</tbody></table></div>`;
	},
	render(data, doctype = "Sales Order") {
		const snapshot = data.snapshot;
		const header = `<div class="d-flex flex-wrap justify-content-between align-items-center mb-3">
		<div class="d-flex flex-wrap align-items-center">${
			snapshot
				? `${this.status(snapshot.planning_status)} <span class="ml-2">${this.status(
						snapshot.execution_status
				  )}</span>`
				: ""
		}</div>
		<div class="d-flex align-items-center"><span class="small text-muted mr-3">${
			data.updated_on
				? this.escape(__("Updated {0}", [frappe.datetime.str_to_user(data.updated_on)]))
				: ""
		}</span>
		<button type="button" class="btn btn-xs btn-default vuna-refresh-transport">${__(
			"Refresh"
		)}</button></div></div>`;
		if (!snapshot && (data.docstatus === 0 || data.docstatus === 2))
			return (
				header +
				`<p class="text-muted">${
					data.docstatus === 0
						? this.escape(
								__("Submit this {0} to start tracking transport progress.", [
									__(doctype),
								])
						  )
						: this.escape(__("This {0} is cancelled.", [__(doctype)]))
				}</p>`
			);
		if (!snapshot)
			return (
				header +
				`<p class="text-muted">${__(
					"Transport progress has not been initialized. Ask your administrator to run the app migration."
				)}</p>`
			);
		if (snapshot.planning_status === "Draft")
			return (
				header +
				`<p class="text-muted">${__(
					"Submit this {0} to start tracking transport progress.",
					[__(doctype)]
				)}</p>`
			);
		if (!snapshot.rows.length)
			return (
				header +
				`<p class="text-muted">${__(
					"This document has no items requiring transport planning."
				)}</p>`
			);
		const exceptions = snapshot.rows.filter((row) => row.rejected > 0).length;
		const measures = snapshot.layout?.metrics || [
			["bundled", "Bundled"],
			["dispatched", "Dispatched"],
			["accepted", "Accepted"],
		];
		return (
			header +
			`<div class="row">${measures
				.map(([field, label]) =>
					this.metric(__(label), snapshot.metrics[field], measures.length === 4 ? 3 : 4)
				)
				.join("")}</div>
		<p class="small text-muted">${__(
			"Percentages show average line coverage; quantities use the source document UOM."
		)}</p>
		${
			exceptions
				? `<div class="alert alert-warning" role="status">${this.escape(
						__("Rejected goods recorded on {0} item line(s).", [exceptions])
				  )}</div>`
				: ""
		}
		<h6 class="mt-4 mb-3">${__("Item Progress")}</h6>${this.quantities(
				snapshot.rows,
				snapshot.layout?.columns
			)}
		<p class="small text-muted">${this.escape(
			__(
				snapshot.layout?.footnote ||
					"Delivery outcomes are separate from stock posting and later returns."
			)
		)}</p>
		<h6 class="mt-4 mb-3">${__("Related Documents")}</h6>${this.movements(data.movements || [])}`
		);
	},
	async refresh(frm) {
		const doctype = frm.doc.doctype || "Sales Order";
		const field = frm.fields_dict?.vuna_transport_progress_html;
		if (!field) return;
		if (frm.is_new() || frm.is_dirty?.()) {
			field.$wrapper.text(
				__("Save this {0} to view its transport progress.", [__(doctype)])
			);
			return;
		}
		const name = frm.doc.name;
		const ticket = (frm._transport_progress_request || 0) + 1;
		frm._transport_progress_request = ticket;
		if (!frm._transport_progress_listener && frappe.realtime?.on) {
			frm._transport_progress_listener = ({ sales_order, source_doctype, source_name }) => {
				if (
					frm.doc.name === (sales_order || source_name) &&
					(frm.doc.doctype || "Sales Order") === (source_doctype || "Sales Order") &&
					!frm.is_dirty?.()
				)
					this.refresh(frm);
			};
			frappe.realtime.on("vuna_transport_progress", frm._transport_progress_listener);
		}
		field.$wrapper.text(__("Loading transport progress…"));
		try {
			const { message } = await frappe.call({
				method:
					doctype === "Sales Order"
						? "vuna_transport.services.planning.source_transport_progress_service.get_sales_order_progress"
						: "vuna_transport.services.planning.source_transport_progress_service.get_source_progress",
				args:
					doctype === "Sales Order"
						? { sales_order: name }
						: { source_doctype: doctype, source_name: name },
			});
			if (frm.doc.name !== name || ticket !== frm._transport_progress_request) return;
			if (frm.is_dirty?.()) {
				field.$wrapper.text(
					__("Save this {0} to view its transport progress.", [__(doctype)])
				);
				return;
			}
			field.$wrapper.html(this.render(message, doctype));
			field.$wrapper.find(".vuna-refresh-transport").on("click", () => this.refresh(frm));
		} catch {
			if (frm.doc.name === name && ticket === frm._transport_progress_request)
				field.$wrapper.text(
					__("Transport progress could not be loaded. Refresh the form to retry.")
				);
		}
	},
};
