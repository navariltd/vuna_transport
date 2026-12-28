"""Safe, actionable validation text shared by planning and document forms."""

from frappe import _
from frappe.utils import escape_html


def document_context(doc):
	name = getattr(doc, "name", None) or _("Unsaved document")
	party = (
		getattr(doc, "customer_name", None)
		or getattr(doc, "customer", None)
		or getattr(doc, "supplier", None)
	)
	source = getattr(doc, "source_document", None) or getattr(doc, "sales_order", None)
	return " · ".join(str(value) for value in (name, party, source) if value)


def planning_message(summary, details, action):
	"""Escape values before Frappe renders messages as HTML, including outside Desk planning."""
	return "<br>".join(escape_html(str(line)) for line in (summary, *details, action) if line)


def conflict_message(label, documents, field, expected=None):
	details = [
		_("{0} — {1}: {2}").format(document_context(doc), label, getattr(doc, field, None) or _("Not set"))
		for doc in documents
	]
	if expected is not None:
		details.append(_("Selected load {0}: {1}").format(label, expected or _("Not set")))
	return planning_message(
		_("Cannot bundle these demands: different {0}.").format(label),
		details,
		_(
			"Bundle these demands separately, or correct {0} on the affected source documents and refresh planning."
		).format(label),
	)
