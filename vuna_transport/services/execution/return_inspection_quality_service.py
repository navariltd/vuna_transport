"""Compatibility for historical QI links; Return Inspection is the quality decision."""

import frappe
from frappe import _


def preserve_legacy_quality_links(inspection):
	"""Keep existing audit evidence without accepting new or edited QI links."""
	get_previous = getattr(inspection, "get_doc_before_save", None)
	previous = get_previous() if callable(get_previous) else None
	links = {row.name: row.get("quality_inspection") for row in previous.results} if previous else {}
	inspection.inspection_required = 0
	for row in inspection.results or []:
		row.quality_inspection = links.get(row.get("name"))


@frappe.whitelist(methods=["POST"])
def create_quality_inspections(return_inspection: str, result_rows: list | str, modified: str) -> dict:
	"""Reject stale clients without creating redundant Quality Inspections."""
	frappe.throw(
		_(
			"Record Accepted or Rejected results directly on Return Inspection. A separate Quality Inspection is no longer required."
		)
	)
