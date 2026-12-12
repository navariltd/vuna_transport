# Copyright (c) 2026, Yovuna Technologies Limited and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from vuna_transport.services.fleet.vehicle_incident_service import (
	validate_incident,
	validate_incident_submission,
)


class VehicleIncident(Document):
	def validate(self):
		from vuna_transport.services.mobile.transport_evidence_service import validate_evidence

		validate_evidence(self)
		validate_incident(self)

	def before_update_after_submit(self):
		from vuna_transport.services.mobile.transport_evidence_service import validate_evidence

		validate_evidence(self)

	def before_submit(self):
		validate_incident_submission(self)
