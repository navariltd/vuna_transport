frappe.pages["dispatch-scan"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Dispatch Scan"),
		single_column: true,
	});

	page.set_secondary_action(
		__("Back to Delivery Notes"),
		() => {
			frappe.set_route("List", "Delivery Note");
		},
		"arrow-left"
	);

	const $content = $(wrapper).find(".layout-main-section");
	frappe
		.call({
			method: "vuna_transport.services.execution.delivery_note_scan_service.get_available_scan_actions",
		})
		.then((response) => {
			const actions = response.message || {};
			const availableActions = ["Loaded", "Dispatched"].filter((action) => actions[action]);
			if (!availableActions.length) {
				$content.html(
					`<div class="alert alert-danger">${__(
						"You do not have permission to scan Delivery Notes."
					)}</div>`
				);
				return;
			}

			$content.html(`
		<div class="dispatch-station">
			<section class="dispatch-station-panel" aria-label="${__("Scanning station")}">
				<div class="station-heading"><h2>${__(
					"Delivery Note scanning"
				)}</h2><span class="station-session">${__("This session")}</span></div>
				<div class="scan-actions" role="group" aria-label="${__("Scan action")}">
					${availableActions
						.map(
							(action, index) =>
								`<button type="button" class="btn scan-action ${
									index === 0 ? "active" : ""
								}" data-action="${action}" aria-pressed="${index === 0}">${
									action === "Loaded" ? __("Mark Loaded") : __("Mark Dispatched")
								}</button>`
						)
						.join("")}
				</div>
				<div class="scan-readiness" role="status" aria-live="polite"></div>
				<p id="dispatch-scan-help" class="scan-help">${__(
					"Scan anywhere on this page · Enter suffix required"
				)}</p>
				<div class="scan-entry">
				<div class="scan-entry-field">
					<label for="dispatch-scan-token">${__("Delivery Note code")}</label>
					<input id="dispatch-scan-token" class="form-control scanner-input" type="text"
						autocomplete="off" autocapitalize="off" spellcheck="false"
						placeholder="${__(
							"Scan or paste a code, then press Enter"
						)}" aria-describedby="dispatch-scan-help">
				</div>
				<button class="btn btn-default start-scan" type="button">${__("Use Camera")}</button>
				</div>
				<div class="scan-capture" role="status" aria-live="polite"></div>
				<div class="scan-result" role="status" aria-live="polite"></div>
			</section>
			<section class="scan-history-section" aria-label="${__("Recent scans")}">
				<div class="station-heading"><h3>${__(
					"Recent scans"
				)}</h3><span class="scan-session-summary"></span></div>
				<p class="scan-history-note">${__(
					"Last 20 attempts on this page. Refreshing clears this list."
				)}</p>
				<ol class="scan-history"></ol>
			</section>
		</div>
	`);

			const $input = $content.find(".scanner-input");
			const escape = frappe.utils.escape_html;
			const history = [];
			let successful = 0,
				warnings = 0,
				errors = 0;
			let outstanding = 0;
			const in_flight = new Map();
			const ready = () => {
				$content
					.find(".scan-readiness")
					.html(
						`<span class="readiness-dot" aria-hidden="true"></span><strong>${__(
							"Ready to scan"
						)}</strong><span class="scan-mode-label">${
							$content.find(".scan-action.active").data("action") === "Loaded"
								? __("Marking as loaded")
								: __("Marking as dispatched")
						}</span><span class="scan-pending-label">${
							outstanding
								? __("{0} awaiting confirmation", [outstanding])
								: __("No scans waiting")
						}</span>`
					);
			};
			const render_history = () => {
				$content
					.find(".scan-session-summary")
					.text(
						__("{0} completed · {1} unchanged · {2} failed", [
							successful,
							warnings,
							errors,
						])
					);
				$content.find(".scan-history").html(
					history.length
						? history
								.map(
									(row) => `
					<li class="scan-history-row"><span class="scan-history-identity"><strong>${escape(
						row.note
					)}</strong>
					${row.customer ? `<span>${escape(row.customer)}</span>` : ""}</span>
					<span class="scan-history-outcome"><span class="scan-outcome scan-outcome-${row.kind}">${escape(
										row.label
									)}</span>
					${
						row.kind !== "success"
							? `<span class="scan-history-detail">${escape(row.message)}</span>`
							: ""
					}</span>
					<time>${escape(row.time)}</time></li>`
								)
								.join("")
						: `<li class="scan-history-empty">${__(
								"Your scanned Delivery Notes will appear here."
						  )}</li>`
				);
			};
			const record_result = (row, { note, customer, kind, label, message }) => {
				if (kind === "success") successful++;
				else if (kind === "warning") warnings++;
				else errors++;
				Object.assign(row, { note, customer, kind, label, message });
				$content.find(".scan-result")
					.html(`<div class="scan-feedback scan-feedback-${kind}">
					<div class="scan-feedback-heading"><strong>${escape(
						note
					)}</strong><span class="scan-outcome scan-outcome-${kind}">${escape(
					label
				)}</span></div>
					${customer ? `<div class="scan-feedback-customer">${escape(customer)}</div>` : ""}
					<p>${escape(message)}</p></div>`);
				render_history();
			};
			ready();
			render_history();
			let pending = Promise.resolve();
			let generation = 0;
			const scan = (token) => {
				token = (token || "").trim();
				if (!token) return;
				const action = $content.find(".scan-action.active").data("action");
				const key = `${action}:${token}`;
				const note = token.startsWith("VUNA-DN-1:")
					? token.split(":")[1]
					: __("Scanned code");
				$input.val("");
				if (in_flight.has(key)) {
					$content
						.find(".scan-capture")
						.text(__("{0} is already queued. Awaiting server confirmation.", [note]));
					return;
				}
				const acceptedIn = generation;
				const row = {
					note,
					kind: "pending",
					label: outstanding ? __("Queued") : __("Captured"),
					message:
						action === "Loaded"
							? __("Loading not yet confirmed.")
							: __("Dispatch not yet confirmed."),
					time: new Date().toLocaleTimeString([], {
						hour: "2-digit",
						minute: "2-digit",
					}),
				};
				in_flight.set(key, row);
				history.unshift(row);
				history.splice(20);
				outstanding++;
				ready();
				render_history();
				$content
					.find(".scan-capture")
					.text(__("Captured {0}. You can scan the next Delivery Note.", [note]));
				pending = pending.then(() => {
					if (acceptedIn !== generation) {
						outstanding--;
						in_flight.delete(key);
						Object.assign(row, {
							kind: "error",
							label: __("Not sent"),
							message: __(
								"You left the page before this scan was sent. Scan it again."
							),
						});
						errors++;
						ready();
						render_history();
						if (!outstanding) $content.find(".scan-capture").text("");
						return;
					}
					return process_scan(token, action, row).finally(() => {
						in_flight.delete(key);
						outstanding--;
						ready();
						if (!outstanding) $content.find(".scan-capture").text("");
					});
				});
			};
			const process_scan = (token, action, row) => {
				row.label = __("Processing");
				render_history();
				// Frappe returns a jQuery thenable, which has no native finally().
				return Promise.resolve()
					.then(() =>
						frappe.call({
							method: "vuna_transport.services.execution.delivery_note_scan_service.scan_delivery_note_qr",
							args: { token, action },
							// Routine validation belongs in the result area, not msgprint.
							silent: true,
						})
					)
					.then((response) => {
						const result = response.message;
						record_result(row, {
							note: result.delivery_note,
							customer: result.customer_name,
							kind: "success",
							label: result.status === "Loaded" ? __("Loaded") : __("Dispatched"),
							message:
								result.status === "Loaded"
									? __("Loading confirmed. Scan the next Delivery Note.")
									: __("Dispatch confirmed. Scan the next Delivery Note."),
						});
					})
					.catch((error) => {
						let message = __(
							"Scan could not be applied. Check the Delivery Note status and your permissions."
						);
						try {
							const response = error?.responseJSON || error;
							const messages = JSON.parse(response?._server_messages || "[]");
							const details = messages
								.map((item) =>
									typeof item === "string" ? JSON.parse(item) : item
								)
								.map((item) => item?.message)
								.filter((item) => typeof item === "string" && item.trim());
							if (details.length) message = details.join(" ");
						} catch {
							// Network errors and malformed payloads use the safe fallback.
						}
						const duplicate =
							(error?.responseJSON || error)?.exc_type ===
							"DeliveryNoteAlreadyScannedError";
						const note = token.startsWith("VUNA-DN-1:")
							? token.split(":")[1]
							: __("Unrecognized code");
						record_result(row, {
							note,
							kind: duplicate ? "warning" : "error",
							label: duplicate ? __("Unchanged") : __("Not applied"),
							message: duplicate
								? action === "Loaded"
									? __("Already loaded. No change made.")
									: __("Already dispatched. No change made.")
								: message,
						});
					});
			};
			$input.on("keydown", (event) => {
				if (event.key !== "Enter" || event.isComposing) return;
				event.preventDefault();
				scan($input.val());
			});
			$input.trigger("focus");

			$content.find(".start-scan").on("click", () => {
				new frappe.ui.Scanner({
					dialog: true,
					on_scan(decoded_result) {
						scan(decoded_result.decodedText);
					},
				}).scan();
			});
			$content.find(".scan-action").on("click", function () {
				$content.find(".scan-action").removeClass("active").attr("aria-pressed", "false");
				$(this).addClass("active").attr("aria-pressed", "true");
				ready();
				$input.trigger("focus");
			});

			const detector = frappe.pages["dispatch-scan"].create_scan_detector();
			const editable = (target) =>
				target?.closest?.(
					"input, textarea, select, [contenteditable]:not([contenteditable='false']), [role='textbox'], [role='spinbutton']"
				);
			const keydown = (event) => {
				if (
					event.defaultPrevented ||
					document.hidden ||
					editable(event.target) ||
					editable(document.activeElement)
				) {
					detector.reset();
					return;
				}
				const token = detector.feed(event);
				if (!token) return;
				// Check layout/dialog visibility once per code, not for every key.
				if (
					!$content.is(":visible") ||
					$(
						".modal:visible, [role='dialog']:visible, [role='alertdialog']:visible, dialog[open]"
					).length
				)
					return;
				event.preventDefault();
				event.stopPropagation();
				scan(token);
			};
			let listening = false;
			const start = () => {
				if (listening) return;
				listening = true;
				window.addEventListener("keydown", keydown, true);
				window.addEventListener("blur", detector.reset, true);
				window.addEventListener("focusin", detector.reset, true);
			};
			$(wrapper)
				.on("show", start)
				.on("hide", () => {
					generation++;
					detector.reset();
					listening = false;
					window.removeEventListener("keydown", keydown, true);
					window.removeEventListener("blur", detector.reset, true);
					window.removeEventListener("focusin", detector.reset, true);
				});
			if ($content.is(":visible")) start();
		});
};

// Same conservative keyboard-wedge timing as VunaPOS. The focused input remains
// available for manual entry and scanners configured with longer key delays.
frappe.pages["dispatch-scan"].create_scan_detector = function () {
	let buffer = "",
		firstAt = 0,
		lastAt = 0,
		overflow = false;
	const reset = () => {
		buffer = "";
		firstAt = lastAt = 0;
		overflow = false;
	};
	return {
		reset,
		feed(event) {
			if (
				event.ctrlKey ||
				event.altKey ||
				event.metaKey ||
				event.isComposing ||
				event.repeat
			) {
				reset();
				return null;
			}
			if (event.key === "Shift") return null;
			const now = event.timeStamp;
			if (now < lastAt || now - lastAt > 80) reset();
			if (event.key === "Enter") {
				const value = buffer.trim();
				const scanned =
					!overflow && value.length >= 4 && (now - firstAt) / buffer.length <= 40;
				reset();
				return scanned ? value : null;
			}
			if (event.key.length !== 1) {
				reset();
				return null;
			}
			if (!buffer) firstAt = now;
			lastAt = now;
			if (buffer.length >= 256) overflow = true;
			if (!overflow) buffer += event.key;
			return null;
		},
	};
};
