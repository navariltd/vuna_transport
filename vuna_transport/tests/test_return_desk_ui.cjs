const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
  const handlers = {};
  const context = {
    __: (value) => value,
    flt: Number,
    frappe: {
      ui: {
        form: {
          on: (kind, events) => {
            handlers[kind] = events;
          },
        },
      },
      db: {
        get_single_value: async () => "Returns",
        get_value: async () => ({
          message: {
            company: "Company",
            disabled: 0,
            is_group: 0,
            warehouse_type: "Stores",
          },
        }),
      },
      model: { can_create: () => true },
      msgprint: () => {},
    },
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
  const buttons = new Map();
  const visibility = new Map();
  const frm = {
    doc: {
      company: "Company",
      docstatus: 0,
      items: [],
      source_documents: [],
      return_context: "Depot",
    },
    perm: [{ write: 1 }],
    is_new: () => true,
    is_dirty: () => false,
    set_value: async (field, value) => {
      const values = typeof field === "string" ? { [field]: value } : field;
      for (const [name, next] of Object.entries(values)) {
        await Promise.resolve();
        if (frm.doc[name] === next) continue;
        frm.doc[name] = next;
        await handlers["Return Request"][name]?.(frm);
      }
    },
    clear_table: (field) => {
      frm.doc[field] = [];
    },
    refresh_fields() {},
    refresh() {},
    toggle_display: (field, visible) => visibility.set(field, visible),
    set_intro() {},
    add_custom_button: (label, action) => buttons.set(label, action),
    remove_custom_button: (label) => buttons.delete(label),
    page: { set_inner_btn_group_as_primary() {} },
  };
  return {
    frm,
    context,
    handlers: handlers["Return Request"],
    buttons,
    visibility,
  };
}

test("switching either return origin clears source state before refresh and preserves shared details", async () => {
  for (const origin of ["Customer", "Depot"]) {
    const { frm, handlers } = fixture();
    const staleFields = [
      "delivery_note",
      "sales_invoice",
      "source_stock_entry",
      "sales_order",
      "delivery_order",
      "delivery_trip",
      "transport_demand",
      "delivery_address",
      "pickup_address",
      "rejecting_warehouse",
      "custody",
      "responsible_party",
      "physical_resolution",
      "commercial_resolution",
      "return_stock_document",
      "credit_note",
      "replacement_sales_order",
      "refund_payment_entry",
      "replacement_delivery_reference",
      "resolved_by",
      "resolved_on",
      "return_remarks",
      "no_further_action_remarks",
      "customer",
      "source_warehouse",
      "delivery_method",
      "transport_arranged_by",
    ];
    for (const field of staleFields) frm.doc[field] = "STALE";
    for (const table of [
      "items",
      "source_documents",
      "return_documents",
      "return_reasons",
      "custody_events",
    ])
      frm.doc[table] = [{ name: "STALE" }];
    for (const field of [
      "expected_return_qty",
      "returned_qty",
      "diverted_qty",
      "return_difference_qty",
    ])
      frm.doc[field] = 12;
    frm.doc.return_context = origin;
    frm.doc.return_source = "Customer Return";
    frm.doc.status = "Awaiting Receipt";
    frm.doc.no_further_action = 1;
    frm.doc.return_warehouse = "Chosen Returns";
    frm.doc.notes = "Keep general notes";
    handlers.onload(frm);
    let refreshed = false;
    frm.refresh = () => {
      for (const field of staleFields)
        assert.equal(frm.doc[field], null, field);
      for (const table of [
        "items",
        "source_documents",
        "return_documents",
        "return_reasons",
        "custody_events",
      ])
        assert.equal(frm.doc[table].length, 0, table);
      for (const field of [
        "expected_return_qty",
        "returned_qty",
        "diverted_qty",
        "return_difference_qty",
        "no_further_action",
      ])
        assert.equal(frm.doc[field], 0, field);
      assert.equal(frm.doc.return_source, "Manual");
      assert.equal(frm.doc.status, "Draft");
      assert.equal(frm.doc.company, "Company");
      assert.equal(frm.doc.return_warehouse, "Chosen Returns");
      assert.equal(frm.doc.notes, "Keep general notes");
      assert.equal(frm._resetting_return_context, false);
      refreshed = true;
    };
    await handlers.return_context(frm);
    assert.equal(refreshed, true);
    assert.equal(frm._return_request_customer, null);
  }
});

test("origin reset leaves submitted, proof-linked and diversion-linked requests untouched", async () => {
  for (const guard of [
    { docstatus: 1 },
    { proof_of_delivery: "POD" },
    { shipment_diversion: "SD" },
  ]) {
    const { frm, handlers } = fixture();
    Object.assign(frm.doc, guard, {
      items: [{ name: "ITEM" }],
      delivery_note: "DN",
    });
    const original = JSON.stringify(frm.doc);
    await handlers.return_context(frm);
    assert.equal(JSON.stringify(frm.doc), original);
  }
});

test("source-table returns hide duplicate header sources while older requests retain their links", () => {
  const definition = JSON.parse(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_request/return_request.json"
      ),
      "utf8"
    )
  );
  const state = fixture();
  for (const [fieldname, context] of [
    ["delivery_note", "Customer"],
    ["sales_invoice", "Customer"],
    ["source_stock_entry", "Depot"],
  ]) {
    const field = definition.fields.find(
      (field) => field.fieldname === fieldname
    );
    state.frm.doc.return_context = context;
    state.frm.doc[fieldname] = "ORIGINAL";
    const visible = () =>
      vm.runInNewContext(field.depends_on.slice(5), { doc: state.frm.doc });
    for (const count of [1, 2]) {
      state.frm.doc.source_documents = Array.from(
        { length: count },
        () => ({})
      );
      state.handlers.refresh(state.frm);
      assert.equal(
        visible(),
        false,
        `${fieldname} duplicates the source table`
      );
      assert.notEqual(
        state.visibility.get(fieldname),
        true,
        "refresh must not unhide duplicates"
      );
    }
    state.frm.doc.source_documents = [];
    assert.equal(
      visible(),
      true,
      "legacy source remains accessible without table rows"
    );
    state.frm.doc[fieldname] = null;
    assert.equal(
      visible(),
      false,
      "empty legacy fields should not occupy the form"
    );
  }
  const order = definition.field_order;
  assert.ok(order.indexOf("source_documents") < order.indexOf("items"));
  assert.ok(order.indexOf("source_section") > order.indexOf("connections_tab"));
  assert.ok(order.indexOf("delivery_trip") > order.indexOf("connections_tab"));
});

test("new requests use the configured same-company receiving warehouse", async () => {
  const state = fixture();
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Returns");
});

test("warehouse default preserves explicit choices and skips other companies", async () => {
  const state = fixture();
  state.frm.doc.return_warehouse = "Chosen";
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Chosen");
  state.frm.doc.return_warehouse = null;
  state.frm.doc.company = "Other";
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, null);
});

test("late default lookup cannot overwrite a user choice", async () => {
  const state = fixture();
  state.context.frappe.db.get_value = async () => {
    state.frm.doc.return_warehouse = "Chosen";
    return { message: { company: "Company" } };
  };
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Chosen");
});

test("submitted manual depot returns expose Desk stock receipt and explain missing pickup method", () => {
  const state = fixture();
  state.frm.doc.docstatus = 1;
  state.frm.is_new = () => false;
  let message;
  state.context.frappe.msgprint = (value) => {
    message = value;
  };
  state.handlers.refresh(state.frm);
  assert.ok(state.buttons.has("Return Stock Entry"));
  assert.ok(state.buttons.has("Assign Pickup to Delivery Trip"));
  state.buttons.get("Assign Pickup to Delivery Trip")();
  assert.match(message, /Delivery Method arranged by Company/);
});
