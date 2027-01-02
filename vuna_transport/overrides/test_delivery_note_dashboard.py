from frappe.tests import UnitTestCase

from vuna_transport.overrides.delivery_note_dashboard import get_data


class TestDeliveryNoteDashboard(UnitTestCase):
	def test_return_request_is_added_to_returns_connections(self):
		data = {
			"non_standard_fieldnames": {},
			"transactions": [{"label": "Returns", "items": ["Stock Entry"]}],
		}

		result = get_data(data)

		self.assertEqual(result["non_standard_fieldnames"]["Return Request"], "return_stock_document")
		self.assertEqual(result["transactions"][0]["items"], ["Stock Entry", "Return Request"])

	def test_transport_connections_are_added_idempotently_without_replacing_erpnext_groups(self):
		data = {
			"transactions": [{"label": "Reference", "items": ["Sales Order"]}],
			"non_standard_fieldnames": {},
		}
		get_data(data)
		get_data(data)
		transport = next(group for group in data["transactions"] if group["label"] == "Transport")
		self.assertEqual(transport["items"], ["Transport Load", "Vehicle Allocation"])
		self.assertEqual(data["transactions"][0]["items"], ["Sales Order"])
		self.assertEqual(len([group for group in data["transactions"] if group["label"] == "Transport"]), 1)
		self.assertTrue(data["method"].endswith("transport_connections_service.get_open_count"))
