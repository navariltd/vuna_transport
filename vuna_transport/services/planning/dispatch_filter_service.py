"""Metadata-driven configured filters with server-controlled planning scope."""

import math

import frappe
from frappe import _

from vuna_transport.services.planning import customer_planning_source as source

FILTER_FIELD_TYPES = {
	"Data",
	"Link",
	"Select",
	"Check",
	"Date",
	"Datetime",
	"Time",
	"Int",
	"Float",
	"Currency",
	"Percent",
	"Duration",
}


def canonical_filter_field(fieldname, doctype=None):
	target = doctype or source.doctype()
	return source.ALIASES.get(fieldname, fieldname) if target == "Transport Demand" else fieldname


def eligible_filter_fields(doctype=None):
	"""Only stored, readable scalar fields can become configured equality filters."""
	target = doctype or source.doctype()
	meta = frappe.get_meta(target)
	readable = set(meta.get_permitted_fieldnames(permission_type="read", with_virtual_fields=False))
	return {
		field.fieldname: {
			"label": _(field.label or field.fieldname),
			"fieldtype": field.fieldtype,
			"options": field.options,
		}
		for field in meta.fields
		if field.fieldname in readable
		and field.fieldname not in PROTECTED_FILTER_FIELDS
		and field.fieldtype in FILTER_FIELD_TYPES
		and not field.get("hidden")
		and not field.get("is_virtual")
	}


def get_field_definition(fieldname, doctype=None):
	return eligible_filter_fields(doctype).get(canonical_filter_field(fieldname, doctype))


def configured_filter_conditions(values, doctype=None):
	target = doctype or source.doctype()
	return [
		[target, canonical_filter_field(key, target), "=", value] for key, value in (values or {}).items()
	]


ALLOWED_FILTER_OPERATORS = {
	"=",
	"!=",
	"like",
	"not like",
	"in",
	"not in",
	">",
	"<",
	">=",
	"<=",
	"between",
	"is",
}
PROTECTED_FILTER_FIELDS = {
	"company",
	"docstatus",
	"status",
	"movement_type",
	"source_document_type",
	"source_document",
	"migration_archived",
	"source_key",
	"amended_from",
}


def get_filter_definitions(company=None, doctype=None):
	"""Return active global additional filter definitions."""
	rows = frappe.get_list(
		"Dispatch Planning Filter",
		filters={"disabled": 0},
		fields=["name", "field_key", "filter_label", "sequence"],
		order_by="sequence asc, filter_label asc",
		limit_page_length=50,
	)
	definitions = []
	filter_definitions = eligible_filter_fields(doctype)
	for row in rows:
		definition = filter_definitions.get(canonical_filter_field(row.field_key, doctype))
		if not definition:
			continue
		definitions.append(
			{
				"name": row.name,
				"field_key": row.field_key,
				"label": row.filter_label or definition["label"],
				"fieldtype": "Select" if definition["fieldtype"] == "Check" else definition["fieldtype"],
				"options": [
					{"label": "", "value": ""},
					{"label": _("Yes"), "value": "1"},
					{"label": _("No"), "value": "0"},
				]
				if definition["fieldtype"] == "Check"
				else definition.get("options"),
				"sequence": row.sequence or 0,
			}
		)
	return sorted(
		definitions,
		key=lambda row: (row["sequence"], row["label"]),
	)


def validate_configured_filters(company, planning_filters, doctype=None):
	"""Return only valid configured filters for a company."""
	if not planning_filters:
		return {}
	if isinstance(planning_filters, str):
		planning_filters = frappe.parse_json(planning_filters)
	if not isinstance(planning_filters, dict):
		frappe.throw(_("Planning filters must be an object."))
	configured = {row["field_key"] for row in get_filter_definitions(company, doctype)}
	unknown = set(planning_filters) - configured
	if unknown:
		frappe.throw(
			_("These Dispatch Planning filters are not configured: {0}.").format(", ".join(sorted(unknown)))
		)
	values = {key: value for key, value in planning_filters.items() if value not in (None, "")}
	fields = eligible_filter_fields(doctype)
	for key, value in values.items():
		if not isinstance(value, (str, int, float, bool)):
			frappe.throw(_("Configured planning filters accept single values, not operators or lists."))
		if isinstance(value, float) and not math.isfinite(value):
			frappe.throw(_("Planning filter numbers must be finite."))
		if fields[canonical_filter_field(key, doctype)]["fieldtype"] == "Check" and value not in (
			0,
			1,
			"0",
			"1",
		):
			frappe.throw(_("Select Yes or No for {0}.").format(key))
	return values


def validate_additional_filters(additional_filters):
	"""Validate native FilterGroup expressions against the active demand metadata."""
	if not additional_filters:
		return []
	if isinstance(additional_filters, str):
		additional_filters = frappe.parse_json(additional_filters)
	if not isinstance(additional_filters, list) or len(additional_filters) > 25:
		frappe.throw(_("Add no more than 25 Transport Demand filters."))
	target = source.doctype()
	meta = frappe.get_meta(target)
	conditions = []
	for item in additional_filters:
		if not isinstance(item, (list, tuple)) or len(item) < 4:
			frappe.throw(_("Invalid Dispatch Planning filter format."))
		doctype, fieldname, operator, value = item[:4]
		if doctype != target:
			frappe.throw(_("Dispatch Planning filters must target {0}.").format(target))
		if fieldname in PROTECTED_FILTER_FIELDS:
			frappe.throw(
				_("The {0} filter is controlled by Dispatch Planning security rules.").format(fieldname)
			)
		if fieldname not in ("name", "creation", "modified", "owner", "modified_by") and not meta.get_field(
			fieldname
		):
			frappe.throw(_("{0} field {1} does not exist or is not permitted.").format(target, fieldname))
		if operator not in ALLOWED_FILTER_OPERATORS:
			frappe.throw(_("Filter operator {0} is not supported.").format(operator))
		conditions.append([target, fieldname, operator, value])
	return conditions


def as_filter_conditions(filters, additional_filters=None):
	"""Convert standard Frappe filter mappings and FilterGroup rows to one safe list."""
	conditions = []
	for fieldname, value in source.filters(filters or {}).items():
		if isinstance(value, (list, tuple)) and len(value) == 2:
			conditions.append([source.doctype(), fieldname, value[0], value[1]])
		else:
			conditions.append([source.doctype(), fieldname, "=", value])
	return conditions + list(additional_filters or [])
