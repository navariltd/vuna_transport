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

function creationFixture(documents = []) {
  const state = fixture();
  state.reloaded = false;
  state.routes = [];
  state.alerts = [];
  state.frm.doc.name = "RR-1";
  state.frm.is_dirty = () => false;
  state.frm.reload_doc = async () => {
    state.reloaded = true;
  };
  state.frappe.call = async (options) => {
    state.calls.push(options);
    return { message: documents };
  };
  state.frappe.set_route = (...args) => {
    assert.equal(
      state.reloaded,
      true,
      "Refresh request connections before navigating"
    );
    state.routes.push(args);
  };
  state.frappe.show_alert = (message) => state.alerts.push(message);
  return state;
}

test("a single return draft opens its actual Stock Entry, Sales Return or Credit Note", async () => {
  for (const doctype of ["Stock Entry", "Delivery Note", "Sales Invoice"]) {
    const state = creationFixture([{ doctype, name: "RETURN-1" }]);
    await state.events["Return Request"].create_return_documents(state.frm);
    assert.deepEqual(state.routes, [["Form", doctype, "RETURN-1"]]);
    assert.equal(state.alerts.length, 0);
  }
});

test("multiple return drafts open a list filtered to the exact returned names", async () => {
  for (const doctype of ["Stock Entry", "Delivery Note", "Sales Invoice"]) {
    const state = creationFixture([
      { doctype, name: "RETURN-1" },
      { doctype, name: "RETURN-2" },
    ]);
    await state.events["Return Request"].create_return_documents(state.frm);
    assert.deepEqual(JSON.parse(JSON.stringify(state.routes)), [
      [
        "List",
        doctype,
        { docstatus: 0, name: ["in", ["RETURN-1", "RETURN-2"]] },
      ],
    ]);
    assert.equal(state.alerts.length, 0);
  }
});

test("an empty creation result refreshes the request without opening an unfiltered list", async () => {
  const state = creationFixture();
  await state.events["Return Request"].create_return_documents(state.frm);
  assert.equal(
    state.calls[0].method,
    "vuna_transport.services.execution.multi_source_return_service.create_return_documents"
  );
  assert.equal(state.calls[0].args.return_request, "RR-1");
  assert.equal(state.reloaded, true);
  assert.equal(state.routes.length, 0);
  assert.equal(state.alerts.length, 1);
});

test("mixed voucher types are not silently lost by routing to only one type's list", async () => {
  const state = creationFixture([
    { doctype: "Delivery Note", name: "RETURN-1" },
    { doctype: "Sales Invoice", name: "RETURN-2" },
  ]);
  await state.events["Return Request"].create_return_documents(state.frm);
  assert.equal(state.routes.length, 0);
  assert.match(state.alerts[0].message, /Review them under Return Documents/);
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
