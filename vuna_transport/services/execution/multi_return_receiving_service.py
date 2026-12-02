"""Split a validated depot receiving proof by original return source and holding warehouse."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from vuna_transport.services.execution.multi_source_return_service import is_multi_source
from vuna_transport.services.shared.security_service import require_document_permission


def request_for_proof(proof):
	if not isinstance(getattr(proof, "dispatch_stock_entry", None), str) or not proof.dispatch_stock_entry:
		return None
	name = frappe.db.get_value("Stock Entry", proof.dispatch_stock_entry, "vuna_return_pickup_proof")
	request_name = frappe.db.get_value("Proof of Delivery", name, "return_request") if name else None
	if not request_name:
		return None
	request = frappe.get_doc("Return Request", request_name)
	return request if is_multi_source(request) else None


def _group_for_row(request, row):
	item = next((item for item in request.items if item.name == row.get("vuna_return_request_item")), None)
	if not item:
		frappe.throw(_("The receiving row must retain its original Return Request Item."))
	return item.source_document_type, item.source_document, row.t_warehouse


def prepare_receipts(proof, *, check_permissions=True, allow_draft_proof=False):
	from vuna_transport.services.execution.transfer_proof_service import _make_receipt_stock_entry

	request = request_for_proof(proof)
	if not request:
		frappe.throw(_("This proof does not belong to a multi-source depot return."))
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	if check_permissions:
		require_document_permission(request, "read")
	frappe.db.savepoint("split_return_receipts")
	try:
		template = _make_receipt_stock_entry(
			proof,
			check_permissions=check_permissions,
			allow_draft_proof=allow_draft_proof,
			ignore_existing=True,
			defer_bundles=True,
		)
		groups = defaultdict(list)
		for row in template.items:
			groups[_group_for_row(request, row)].append(row)
		existing = {}
		for name in frappe.get_all(
			"Stock Entry", filters={"vuna_transport_proof": proof.name, "docstatus": ["!=", 2]}, pluck="name"
		):
			doc = frappe.get_doc("Stock Entry", name)
			key = doc.get("vuna_return_source_type"), doc.get("vuna_return_source"), doc.to_warehouse
			if key in existing or key not in groups:
				frappe.throw(_("Review the existing receipt documents before splitting this proof."))
			existing[key] = doc
		result = []
		for key, rows in groups.items():
			if key in existing:
				doc = existing[key]
				if check_permissions:
					require_document_permission(doc, "read")
				result.append(doc)
				continue
			doc = frappe.copy_doc(template)
			doc.docstatus = 0
			doc.set("items", [frappe.copy_doc(row) for row in rows])
			doc.vuna_return_request = request.name
			doc.vuna_return_source_type, doc.vuna_return_source, doc.to_warehouse = key
			doc.flags.ignore_permissions = not check_permissions
			doc.insert(ignore_permissions=not check_permissions)
			result.append(doc)
	except Exception:
		frappe.db.rollback(save_point="split_return_receipts")
		raise
	return result


def post_receipts(proof):
	frappe.db.savepoint("post_split_receipts")
	try:
		documents = prepare_receipts(proof, check_permissions=False)
		for doc in documents:
			if doc.docstatus == 0:
				doc.flags.ignore_permissions = True
				doc.submit()
	except Exception:
		frappe.db.rollback(save_point="post_split_receipts")
		raise
	return documents[0].name if documents else None


def validate_receipt(doc, proof, request):
	"""Exact proof subset per source; a source cannot borrow another source's rows."""
	from vuna_transport.services.execution.depot_custody_service import receipt_groups
	from vuna_transport.services.execution.transfer_proof_service import proof_context, stock_identities

	task = frappe.get_doc("Transport Trip Task", proof.transport_trip_task)
	_trip, loading = proof_context(task)
	demand = frappe.get_doc("Transport Demand", task.transport_demand)
	if (
		request.docstatus != 1
		or request.return_context != "Depot"
		or doc.get("vuna_return_request") != request.name
		or proof.proof_type != "Transfer Receipt"
	):
		frappe.throw(_("Receiving stock must belong to the approved depot Return Request."))
	if proof.docstatus != 1 and not (proof.docstatus == 0 and doc.docstatus == 0):
		frappe.throw(_("Receiving stock requires its validated receiving proof."))
	if (
		doc.add_to_transit
		or doc.outgoing_stock_entry != loading.name
		or doc.company != request.company
		or doc.purpose != "Material Transfer"
	):
		frappe.throw(_("The receiving document must retain its original pickup loading voucher."))
	key = doc.vuna_return_source_type, doc.vuna_return_source, doc.to_warehouse
	sources = {row.name: row for row in loading.items}
	expected = {}
	for group in receipt_groups(proof):
		source = sources.get(group.result.source_row)
		if not source:
			frappe.throw(_("The receiving proof contains an unknown pickup row."))
		target = demand.destination_warehouse if group.kind == "Accepted" else proof.rejected_goods_warehouse
		probe = frappe._dict(vuna_return_request_item=source.vuna_return_request_item, t_warehouse=target)
		if _group_for_row(request, probe) == key:
			expected[(group.result.name, group.kind)] = group
	if not expected or not doc.items:
		frappe.throw(_("Select one original source and receiving warehouse from this proof."))
	if frappe.db.exists(
		"Stock Entry",
		{
			"vuna_transport_proof": proof.name,
			"vuna_return_source_type": key[0],
			"vuna_return_source": key[1],
			"to_warehouse": key[2],
			"docstatus": ["!=", 2],
			"name": ["!=", doc.name or ""],
		},
	):
		frappe.throw(_("This source/warehouse already has an active receipt for the proof."))
	seen = set()
	for row in doc.items:
		identity = (
			row.get("vuna_transport_proof_item"),
			row.get("vuna_transport_proof_outcome") or "Accepted",
		)
		group = expected.get(identity)
		source = sources.get(row.ste_detail)
		if group and (row.ste_detail != group.result.source_row or row.stock_uom != group.result.stock_uom):
			frappe.throw(_("Receiving must preserve the proof's exact source row and stock UOM."))
		if (
			not group
			or identity in seen
			or not source
			or row.against_stock_entry != loading.name
			or row.item_code != group.result.item_code
			or row.uom != group.result.uom
			or flt(row.conversion_factor) != flt(group.result.conversion_factor)
			or row.s_warehouse != loading.to_warehouse
			or row.t_warehouse != key[2]
			or row.vuna_return_request_item != source.vuna_return_request_item
			or abs(flt(row.qty) - flt(group.qty)) > 1e-6
		):
			frappe.throw(_("Receipt rows must match their source-specific proof quantities and warehouses."))
		actual = stock_identities(row)
		serials = [serial for value in actual.values() for serial in value["serials"]]
		if (
			set(actual) != {group.result.batch_no or ""}
			or set(serials) != set((group.serial_no or "").splitlines())
			or abs(
				sum(value["stock_qty"] for value in actual.values())
				- flt(group.qty) * flt(group.result.conversion_factor)
			)
			> 1e-6
		):
			frappe.throw(_("Receiving batches, serials and stock quantities must match the proof."))
		seen.add(identity)
	if seen != set(expected):
		frappe.throw(_("Keep every received row for this source/warehouse group."))
	_validate_approved_balance(doc, request)


def _validate_approved_balance(doc, request):
	from vuna_transport.services.execution.multi_source_return_service import posted_stock

	posted = posted_stock(request, excluding=(doc.doctype, doc.name))
	approved = {row.name: row for row in request.items}
	used = defaultdict(float)
	for row in doc.items:
		ref = row.vuna_return_request_item
		item = approved.get(ref)
		used[ref] += abs(flt(row.qty) * flt(row.conversion_factor))
		if (
			not item
			or used[ref] + flt(posted.get(ref))
			> flt(item.requested_return_qty) * flt(item.conversion_factor) + 1e-6
		):
			frappe.throw(_("Receiving exceeds the approved return quantity for this source item."))
	_validate_loading_balance(doc)


def _posted_loading_rows(loading_name, excluding=None):
	rows = []
	for name in frappe.get_all(
		"Stock Entry",
		filters={"outgoing_stock_entry": loading_name, "docstatus": 1, "name": ["!=", excluding or ""]},
		pluck="name",
	):
		rows.extend(frappe.get_doc("Stock Entry", name).items)
	return rows


def _validate_loading_balance(doc):
	from vuna_transport.services.execution.transfer_proof_service import stock_identities

	loading = frappe.get_doc("Stock Entry", doc.outgoing_stock_entry)
	frappe.db.get_value("Stock Entry", loading.name, "name", for_update=True)
	sources = {row.name: row for row in loading.items}
	quantities, serials = defaultdict(float), set()
	for row in [*_posted_loading_rows(loading.name, doc.name), *doc.items]:
		source = sources.get(row.ste_detail)
		if not source:
			frappe.throw(_("Receiving row does not belong to the pickup loading voucher."))
		allowed = stock_identities(source)
		for batch, identity in stock_identities(row).items():
			quantities[(source.name, batch)] += identity["stock_qty"]
			chosen = set(identity["serials"])
			if (
				batch not in allowed
				or quantities[(source.name, batch)] > allowed[batch]["stock_qty"] + 1e-6
				or serials.intersection(chosen)
				or not chosen.issubset(allowed[batch]["serials"])
			):
				frappe.throw(
					_("Cumulative receiving quantities, batches or serials exceed the actual pickup.")
				)
			serials.update(chosen)


def validate_transit_receipt(doc, request):
	if doc.get("vuna_transport_proof"):
		proof = frappe.get_doc("Proof of Delivery", doc.vuna_transport_proof)
		owner = request_for_proof(proof)
		if not owner or owner.name != request.name:
			frappe.throw(_("The receiving proof belongs to another Return Request."))
		return validate_receipt(doc, proof, request)
	loading = frappe.get_doc("Stock Entry", doc.outgoing_stock_entry)
	proof = (
		frappe.get_doc("Proof of Delivery", loading.vuna_return_pickup_proof)
		if loading.get("vuna_return_pickup_proof")
		else None
	)
	if (
		not proof
		or proof.docstatus != 1
		or proof.return_request != request.name
		or loading.docstatus != 1
		or not loading.add_to_transit
		or request.return_context != "Depot"
		or doc.company != request.company
		or doc.purpose != "Material Transfer"
		or doc.add_to_transit
	):
		frappe.throw(_("End Transit must use this Return Request's posted pickup loading voucher."))
	if proof.get("transport_trip_task") and not frappe.db.get_value(
		"Transport Trip Task", proof.transport_trip_task, "return_request"
	):
		frappe.throw(_("Record the planned receiving task proof before creating its receipt."))
	sources = {row.name: row for row in loading.items}
	seen = set()
	from vuna_transport.services.execution.transfer_proof_service import stock_identities

	for row in doc.items:
		source = sources.get(row.ste_detail)
		if (
			not source
			or row.ste_detail in seen
			or row.against_stock_entry != loading.name
			or row.vuna_return_request_item != source.vuna_return_request_item
			or _group_for_row(request, row)[:2] != (doc.vuna_return_source_type, doc.vuna_return_source)
			or row.item_code != source.item_code
			or row.uom != source.uom
			or row.stock_uom != source.stock_uom
			or flt(row.conversion_factor) != flt(source.conversion_factor)
			or row.s_warehouse != loading.to_warehouse
			or row.t_warehouse != request.return_warehouse
			or not (0 < flt(row.qty) <= flt(source.qty))
		):
			frappe.throw(
				_("Receive only the selected source's collected items into the approved return warehouse.")
			)
		allowed, actual = stock_identities(source), stock_identities(row)
		if not set(actual).issubset(allowed) or any(
			not set(value["serials"]).issubset(allowed[batch]["serials"]) for batch, value in actual.items()
		):
			frappe.throw(_("Receiving batches and serials must match the pickup."))
		seen.add(row.ste_detail)
	if not seen:
		frappe.throw(_("Add collected goods before receiving this return."))
	_validate_approved_balance(doc, request)


def create_pickup_receipts(request):
	frappe.db.savepoint("pickup_return_receipts")
	try:
		return _create_pickup_receipts(request)
	except Exception:
		frappe.db.rollback(save_point="pickup_return_receipts")
		raise


def _create_pickup_receipts(request):
	"""None means no collection work; never move depot stock again after pickup."""
	from vuna_transport.services.execution.transfer_proof_service import stock_identities

	proofs = frappe.get_all(
		"Proof of Delivery",
		filters={"return_request": request.name, "proof_type": "Return Pickup", "docstatus": ["!=", 2]},
		pluck="name",
	)
	from vuna_transport.services.execution.return_followup_service import collection_stock

	if not proofs and collection_stock(request) is None:
		return None
	result = []
	for name in proofs:
		proof = frappe.get_doc("Proof of Delivery", name)
		if proof.docstatus != 1:
			continue
		if proof.get("transport_trip_task") and not frappe.db.get_value(
			"Transport Trip Task", proof.transport_trip_task, "return_request"
		):
			if proof.get("dispatch_stock_entry"):
				for receipt_name in frappe.get_all(
					"Proof of Delivery",
					filters={
						"dispatch_stock_entry": proof.dispatch_stock_entry,
						"proof_type": "Transfer Receipt",
						"docstatus": 1,
					},
					pluck="name",
				):
					result.extend(prepare_receipts(frappe.get_doc("Proof of Delivery", receipt_name)))
			continue
		for loading_name in frappe.get_all(
			"Stock Entry",
			filters={"vuna_return_pickup_proof": proof.name, "docstatus": 1, "add_to_transit": 1},
			pluck="name",
		):
			loading = frappe.get_doc("Stock Entry", loading_name)
			require_document_permission(loading, "read")
			loading_posted, used_serials = defaultdict(float), set()
			for received in _posted_loading_rows(loading.name):
				for identity in stock_identities(received).values():
					loading_posted[received.ste_detail] += identity["stock_qty"]
					used_serials.update(identity["serials"])
			groups = defaultdict(list)
			for row in loading.items:
				key = _group_for_row(
					request,
					frappe._dict(
						vuna_return_request_item=row.vuna_return_request_item,
						t_warehouse=request.return_warehouse,
					),
				)[:2]
				groups[key].append(row)
			for key, rows in groups.items():
				existing = frappe.db.get_value(
					"Stock Entry",
					{
						"vuna_return_request": request.name,
						"outgoing_stock_entry": loading.name,
						"vuna_return_source_type": key[0],
						"vuna_return_source": key[1],
						"docstatus": 0,
					},
					"name",
				)
				if existing:
					doc = frappe.get_doc("Stock Entry", existing)
					require_document_permission(doc, "read")
					result.append(doc)
					continue
				doc = frappe.new_doc("Stock Entry")
				doc.update(
					dict(
						company=request.company,
						stock_entry_type="Material Transfer",
						purpose="Material Transfer",
						outgoing_stock_entry=loading.name,
						vuna_return_request=request.name,
						vuna_return_source_type=key[0],
						vuna_return_source=key[1],
						from_warehouse=loading.to_warehouse,
						to_warehouse=request.return_warehouse,
					)
				)
				for row in rows:
					qty = max(flt(row.transfer_qty) - loading_posted[row.name], 0) / flt(
						row.conversion_factor
					)
					if qty <= 0:
						continue
					identities = stock_identities(row)
					for batch, identity in identities.items():
						if len(identities) > 1:
							frappe.throw(_("Receive a split-batch pickup using a receiving proof."))
						doc.append(
							"items",
							dict(
								item_code=row.item_code,
								qty=qty,
								uom=row.uom,
								stock_uom=row.stock_uom,
								conversion_factor=row.conversion_factor,
								s_warehouse=loading.to_warehouse,
								t_warehouse=request.return_warehouse,
								against_stock_entry=loading.name,
								ste_detail=row.name,
								vuna_return_request_item=row.vuna_return_request_item,
								use_serial_batch_fields=1,
								batch_no=batch or None,
								serial_no="\n".join(
									serial for serial in identity["serials"] if serial not in used_serials
								),
							),
						)
				if doc.items:
					doc.insert()
					result.append(doc)
	if not result:
		frappe.throw(
			_(
				"No collected goods are ready to receive. Complete pickup and the planned receiving proof, where applicable."
			)
		)
	return result


def receiving_complete(proof):
	from vuna_transport.services.execution.depot_custody_service import receipt_groups

	totals = defaultdict(float)
	for name in frappe.get_all(
		"Stock Entry", filters={"vuna_transport_proof": proof.name, "docstatus": 1}, pluck="name"
	):
		for row in frappe.get_doc("Stock Entry", name).items:
			totals[
				(row.vuna_transport_proof_item, row.get("vuna_transport_proof_outcome") or "Accepted")
			] += flt(row.transfer_qty)
	return all(
		abs(totals[(group.result.name, group.kind)] - flt(group.qty) * flt(group.result.conversion_factor))
		< 1e-6
		for group in receipt_groups(proof)
	)
