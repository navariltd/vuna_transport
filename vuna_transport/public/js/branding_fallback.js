(() => {
	const DEFAULT_LOGO = "/assets/vuna_transport/images/vuna_transport.png";

	function getActiveCustomLogo() {
		const app = (frappe.boot?.app_data || []).find((row) => row.app_name === "vuna_transport");
		const logo = app?.app_logo_url;
		if (!logo || logo === DEFAULT_LOGO) return null;
		return logo;
	}

	document.addEventListener(
		"error",
		(event) => {
			const img = event.target;
			if (!img || img.tagName !== "IMG") return;
			if (img.dataset.vunaTransportFallbackApplied === "1") return;

			const customLogo = getActiveCustomLogo();
			if (!customLogo) return;

			const srcAttr = img.getAttribute("src") || "";
			if (srcAttr === customLogo || img.src.endsWith(customLogo)) {
				img.dataset.vunaTransportFallbackApplied = "1";
				img.src = DEFAULT_LOGO;
			}
		},
		true
	);
})();
