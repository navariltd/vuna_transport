const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture(values = {}) {
  const events = {};
  const row = {
    uom: "Pcs",
    _return_uom: "Carton",
    conversion_factor: 12,
    requested_return_qty: 2,
    delivered_qty: 2,
    remaining_qty: 2,
    stock_uom: "Pcs",
    delivery_note_item: "DNI",
    ...values,
  };
  const calls = [];
  const frappe = {
    ui: {
      form: {
        on: (type, handlers) => {
          events[type] = handlers;
        },
      },
    },
    get_doc: () => row,
    call: async (options) => {
      calls.push(options);
      return {
        message: {
          conversion_factor: row.uom === "Pcs" ? 1 : 12,
          stock_uom: "Pcs",
        },
      };
    },
    model: {
      set_value: async (cdt, cdn, field, value) => {
        if (typeof field === "string") row[field] = value;
        else Object.assign(row, field);
      },
    },
  };
  const context = {
    frappe,
    flt: (value) => Number(value) || 0,
    __: (value) => value,
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_request/return_request.js"
      ),
      "utf8"
    ),
    context
  );
  const frm = { doc: { docstatus: 0, items: [row] } };
  return {
    row,
    frm,
    frappe,
    calls,
    context,
    events,
    change: () =>
      events["Return Request Item"].uom(frm, "Return Request Item", "RRI"),
  };
}

test("changing cartons to pieces preserves stock quantity", async () => {
  const state = fixture();
  await state.change();
  assert.equal(state.row.requested_return_qty, 24);
  assert.equal(state.row.delivered_qty, 24);
  assert.equal(state.row.remaining_qty, 24);
  assert.equal(state.row.conversion_factor, 1);
  assert.equal(state.calls[0].args.source_doctype, "Delivery Note Item");
});

test("changing back to cartons does not multiply quantities twice", async () => {
  const state = fixture();
  await state.change();
  state.row.uom = "Carton";
  await state.change();
  assert.equal(state.row.requested_return_qty, 2);
  assert.equal(state.row.conversion_factor, 12);
});

test("submitted requests do not change unit or quantities", async () => {
  const state = fixture();
  state.frm.doc.docstatus = 1;
  await state.change();
  assert.equal(state.calls.length, 0);
  assert.equal(state.row.requested_return_qty, 2);
});

test("invalid UOM restores previous selection and leaves quantities unchanged", async () => {
  const state = fixture();
  state.frappe.call = async () => {
    throw new Error("Invalid UOM");
  };
  await assert.rejects(state.change, /Invalid UOM/);
  assert.equal(state.row.uom, "Carton");
  assert.equal(state.row.conversion_factor, 12);
  assert.equal(state.row.requested_return_qty, 2);
  assert.equal(state.row._changing_return_uom, false);
});

test("source stock invoices and depot receipts resolve the matching parent", async () => {
  for (const [fields, expected] of [
    [
      { delivery_note_item: null, sales_invoice_item: "SII" },
      "Sales Invoice Item",
    ],
    [
      { delivery_note_item: null, stock_entry_detail: "SED" },
      "Stock Entry Detail",
    ],
    [
      { delivery_note_item: null, source_pod_item: "PODI" },
      "Proof of Delivery Item",
    ],
  ]) {
    const state = fixture(fields);
    await state.change();
    assert.equal(state.calls[0].args.source_doctype, expected);
  }
});

test("UOM is editable in draft but conversion factor remains server-owned", () => {
  const metadata = JSON.parse(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_request_item/return_request_item.json"
      ),
      "utf8"
    )
  );
  const uom = metadata.fields.find((field) => field.fieldname === "uom");
  const factor = metadata.fields.find(
    (field) => field.fieldname === "conversion_factor"
  );
  assert.ok(!uom.read_only);
  assert.ok(!uom.allow_on_submit);
  assert.equal(factor.read_only, 1);
});

test("Get Items uses the inline document action without clearing an existing piece-based return", async () => {
  const state = fixture({ conversion_factor: 1, requested_return_qty: 5 });
  Object.assign(state.frm.doc, {
    customer: "Customer",
    source_documents: [
      { document_type: "Delivery Note", source_document: "DN" },
    ],
  });
  state.frm.toggle_display = () => {};
  const calls = [];
  state.frm.call = async (options) => {
    calls.push(options);
    return { message: 0 };
  };
  state.frm.refresh_fields = () => {};
  state.frm.dirty = () => {};
  state.frappe.show_alert = () => {};
  await state.events["Return Request"].get_items(state.frm);
  assert.equal(calls[0].method, "get_items");
  assert.equal(calls[0].doc, state.frm.doc);
  assert.equal(state.frm.doc.items[0], state.row);
  assert.equal(state.row.uom, "Pcs");
  assert.equal(state.row.requested_return_qty, 5);
});

test("Get Items is a Button field alongside source documents, not a toolbar action", () => {
  const root = path.join(
    __dirname,
    "../vuna_transport/doctype/return_request/"
  );
  const metadata = JSON.parse(
    fs.readFileSync(path.join(root, "return_request.json"), "utf8")
  );
  assert.equal(
    metadata.fields.find((field) => field.fieldname === "get_items").fieldtype,
    "Button"
  );
  assert.ok(
    metadata.field_order.indexOf("source_documents") <
      metadata.field_order.indexOf("get_items")
  );
  assert.ok(
    metadata.field_order.indexOf("get_items") <
      metadata.field_order.indexOf("items")
  );
  const script = fs.readFileSync(path.join(root, "return_request.js"), "utf8");
  assert.ok(!script.includes('__("Get Delivered Items")'));
  assert.ok(!script.includes('__("Get Received Items")'));
});

test("source-specific document creation keeps users on the request with review links", async () => {
  const state = fixture();
  let reloaded = false;
  state.frm.doc.name = "RR-1";
  state.frm.is_dirty = () => false;
  state.frm.reload_doc = async () => {
    reloaded = true;
  };
  state.frappe.show_alert = () => {};
  await state.events["Return Request"].create_return_documents(state.frm);
  assert.equal(
    state.calls[0].method,
    "vuna_transport.services.execution.multi_source_return_service.create_return_documents"
  );
  assert.equal(state.calls[0].args.return_request, "RR-1");
  assert.equal(reloaded, true);
});

test("document creation never submits unsaved return edits", async () => {
  const state = fixture();
  state.frm.is_dirty = () => true;
  let message;
  state.frappe.msgprint = (value) => {
    message = value;
  };
  await state.events["Return Request"].create_return_documents(state.frm);
  assert.equal(state.calls.length, 0);
  assert.match(message, /Save your changes/);
});
