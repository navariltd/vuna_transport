from frappe import _


def get_data():
	return {
		"fieldname": "transport_handover",
		"non_standard_fieldnames": {"Delivery Trip": "vuna_transport_handover"},
		"internal_links": {"Delivery Note": ["items", "delivery_note"]},
		"transactions": [
			{"label": _("Onward Dispatch"), "items": ["Vehicle Allocation", "Delivery Trip"]},
			{"label": _("Original Documents"), "items": ["Delivery Note"]},
		],
	}
