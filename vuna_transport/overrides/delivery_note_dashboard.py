"""Extend Delivery Note connections with transport lineage and return cases."""

from frappe import _

from vuna_transport.services.execution.transport_connections_service import METHOD


def get_data(data):
	data["method"] = METHOD
	data.setdefault("non_standard_fieldnames", {})["Return Request"] = "return_stock_document"
	data.setdefault("transactions", [])
	returns = next((row for row in data["transactions"] if row["label"] == _("Returns")), None)
	if returns:
		if "Return Request" not in returns["items"]:
			returns["items"].append("Return Request")
	else:
		data["transactions"].append({"label": _("Returns"), "items": ["Return Request"]})
	transport = next((row for row in data["transactions"] if row["label"] == _("Transport")), None)
	if transport is None:
		transport = {"label": _("Transport"), "items": []}
		data["transactions"].append(transport)
	for doctype in ("Transport Load", "Vehicle Allocation"):
		if doctype not in transport["items"]:
			transport["items"].append(doctype)
	return data
