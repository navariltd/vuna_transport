from frappe import _


def get_data():
	return {
		"internal_links": {
			"Delivery Note": "sales_return",
			"Return Request": "return_request",
			"Stock Entry": "stock_entry",
		},
		"transactions": [
			{"label": _("Return Case"), "items": ["Return Request", "Delivery Note"]},
			{"label": _("Disposition"), "items": ["Stock Entry"]},
		],
	}
