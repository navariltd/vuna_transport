from frappe import _

from vuna_transport.services.execution.transport_connections_service import METHOD


def get_data():
	return {
		"method": METHOD,
		"fieldname": "vuna_vehicle_allocation",
		"transactions": [{"label": _("Dispatch Execution"), "items": ["Delivery Note"]}],
	}
