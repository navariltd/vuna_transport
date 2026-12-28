from frappe import _


def get_data():
	return {
		"fieldname": "vuna_onboarding",
		"internal_links": {"Vehicle": "vehicle"},
		"transactions": [{"label": _("Vehicle"), "items": ["Vehicle"]}],
	}
