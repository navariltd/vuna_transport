const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function setup(items) {
  let prompt, dialog, created;
  const calls = [];
  const frappe = {
    provide() {},
    utils: {
      escape_html: (value) =>
        String(value).replace(
          /[&<>"']/g,
          (character) =>
            ({
              "&": "&amp;",
              "<": "&lt;",
              ">": "&gt;",
              '"': "&quot;",
              "'": "&#39;",
            }[character])
        ),
    },
    call: async (args) => {
      calls.push(args);
      return { message: items };
    },
    prompt: (_fields, callback) => {
      prompt = callback;
    },
    new_doc: (kind, options, callback) => {
      created = { doctype: kind, ...options };
      callback(created);
    },
    model: {
      add_child: (doc) => {
        const row = {};
        doc.items.push(row);
        return row;
      },
      set_value: async (_kind, name, key, value) => {
        items.find((row) => row.name === name)[key] = value;
      },
    },
    ui: {
      Dialog: class {
        constructor(options) {
          Object.assign(this, options);
          dialog = this;
        }
        show() {}
        hide() {}
      },
    },
    msgprint: (message) => calls.push(message),
  };
  const vuna_transport = {};
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/inspection_transfers.js"),
      "utf8"
    ),
    {
      frappe,
      vuna_transport,
      __: (value, args = []) =>
        value.replace(/\{(\d+)\}/g, (_match, index) => String(args[index])),
      format_number: (value) => String(value),
    }
  );
  return {
    actions: vuna_transport.inspection_transfers,
    frappe,
    calls,
    choose: (result) => prompt({ result }),
    dialog: () => dialog,
    created: () => created,
  };
}

test("inspection starts an unsaved standard transfer for only the selected outcome", async () => {
  const rows = [
    {
      vuna_return_inspection: "RI",
      vuna_return_inspection_result: "A",
      qty: 30,
      t_warehouse: "Tea",
    },
  ];
  const state = setup(rows);
  state.actions.create({ doc: { name: "RI", company: "Company" } });
  await state.choose("Accepted");
  assert.equal(state.calls[0].args.result, "Accepted");
  assert.equal(state.created().purpose, "Material Transfer");
  assert.equal(state.created().vuna_inspection_transfer, 1);
  assert.equal(state.created().items[0].vuna_return_inspection_result, "A");
  assert.equal(
    state.calls.some((call) => /insert|submit/.test(call.method || "")),
    false
  );
});

test("split keeps the inspection identity and conserves quantity across destinations", async () => {
  const source = {
    name: "ROW",
    doctype: "Stock Entry Detail",
    idx: 1,
    item_code: "MILK",
    qty: 100,
    transfer_qty: 100,
    conversion_factor: 1,
    uom: "Litre",
    stock_uom: "Litre",
    t_warehouse: "Sales",
    s_warehouse: "Returns",
    batch_no: "B1",
    vuna_return_inspection: "RI",
    vuna_return_inspection_result: "A",
  };
  const state = setup([source]);
  const added = [];
  state.actions.split({
    doc: { company: "Company", items: [source] },
    add_child: (_table, row) => added.push(row),
    refresh_field() {},
    dirty() {},
  });
  await state
    .dialog()
    .primary_action({ row: "ROW", qty: 30, warehouse: "Tea" });
  assert.equal(source.qty, 70);
  assert.equal(added[0].qty, 30);
  assert.equal(added[0].t_warehouse, "Tea");
  assert.equal(
    added[0].vuna_return_inspection_result,
    source.vuna_return_inspection_result
  );
  assert.equal(added[0].batch_no, source.batch_no);
});

test("invalid split quantities do not change the original or add rows", async () => {
  const source = {
    name: "ROW",
    idx: 1,
    qty: 10,
    vuna_return_inspection_result: "A",
  };
  const state = setup([source]);
  state.actions.split({
    doc: { items: [source] },
    add_child() {
      assert.fail("invalid split added a row");
    },
  });
  for (const qty of [0, -1, 10, 11, NaN])
    await state.dialog().primary_action({ row: "ROW", qty, warehouse: "Tea" });
  assert.equal(source.qty, 10);
});

test("serial split requires matching serials and leaves the remainder on the original", async () => {
  const source = {
    name: "ROW",
    doctype: "Stock Entry Detail",
    idx: 1,
    qty: 2,
    conversion_factor: 1,
    serial_no: "S1\nS2",
    vuna_return_inspection_result: "A",
  };
  const state = setup([source]);
  const added = [];
  state.actions.split({
    doc: { items: [source] },
    add_child: (_table, row) => added.push(row),
    refresh_field() {},
    dirty() {},
  });
  await state.dialog().primary_action({
    row: "ROW",
    qty: 1,
    warehouse: "Tea",
    serial_no: "FOREIGN",
  });
  assert.equal(added.length, 0);
  await state
    .dialog()
    .primary_action({ row: "ROW", qty: 1, warehouse: "Tea", serial_no: "S1" });
  assert.equal(source.serial_no, "S2");
  assert.equal(added[0].serial_no, "S1");
});

test("cancelling a disposition does not cascade through request navigation backlinks", async () => {
  let handlers;
  const frappe = {
    ui: {
      form: {
        on: (_kind, events) => {
          handlers = events;
        },
      },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/return_pickup_stock_entry.js"),
      "utf8"
    ),
    { frappe }
  );
  const frm = {
    doc: { docstatus: 1, vuna_inspection_transfer: 1 },
    ignore_doctypes_on_cancel_all: ["Serial and Batch Bundle"],
  };
  await handlers.refresh(frm);
  assert.deepEqual(Array.from(frm.ignore_doctypes_on_cancel_all), [
    "Serial and Batch Bundle",
    "Return Request",
  ]);
  assert.ok(!frm.ignore_doctypes_on_cancel_all.includes("Return Inspection"));
});

test("progress summary escapes identifiers and does not round incomplete transfers to 100 percent", () => {
  const { actions } = setup([]);
  const html = actions.progress_summary([
    {
      item_code: '<img src=x onerror="bad()">',
      stock_uom: "Pcs",
      result: "Accepted",
      inspected: 10000,
      transferred: 9999.9995,
      percentage: 99.999995,
      pending: 0.0005,
      reserved: 0,
    },
  ]);
  assert.ok(html.includes("&lt;img"));
  assert.ok(!html.includes("<img"));
  assert.ok(html.includes('aria-valuenow="99.9"'));
  assert.ok(!html.includes('aria-valuenow="100"'));
});

function progressForm() {
  let html = "";
  return {
    doc: { name: "RI", docstatus: 1 },
    fields_dict: {
      transfer_summary: {
        $wrapper: {
          html: (value) => {
            html = value;
          },
          text: (value) => {
            html = value;
          },
          empty: () => {
            html = "";
          },
        },
      },
    },
    remove_custom_button() {},
    html: () => html,
  };
}

test("main-tab progress renders from the same read-only response without requiring Connections", async () => {
  const state = setup({
    rows: [],
    groups: [
      {
        item_code: "F61",
        stock_uom: "Pcs",
        result: "Accepted",
        inspected: 100,
        transferred: 25,
        percentage: 25,
        reserved: 50,
        pending: 75,
      },
    ],
    entries: [],
  });
  const frm = progressForm();
  await state.actions.progress(frm);
  assert.equal(state.calls.length, 1);
  assert.ok(frm.html().includes('aria-valuenow="25"'));
  assert.ok(frm.html().includes("75 Pcs pending"));
  assert.ok(frm.html().includes("50 reserved in drafts"));
});

test("an older progress response cannot overwrite a newer transfer result", async () => {
  const state = setup([]);
  const pending = [];
  state.frappe.call = () => new Promise((resolve) => pending.push(resolve));
  const frm = progressForm();
  const old = state.actions.progress(frm);
  const current = state.actions.progress(frm);
  const result = (transferred) => ({
    message: {
      rows: [],
      groups: [
        {
          item_code: "F61",
          stock_uom: "Pcs",
          result: "Accepted",
          inspected: 100,
          transferred,
          percentage: transferred,
          pending: 100 - transferred,
        },
      ],
      entries: [],
    },
  });
  pending[1](result(100));
  await current;
  assert.ok(frm.html().includes('aria-valuenow="100"'));
  pending[0](result(25));
  await old;
  assert.ok(frm.html().includes('aria-valuenow="100"'));
  assert.ok(!frm.html().includes('aria-valuenow="25"'));
});

test("Transfer Progress is a submitted-only main-tab section before Connections", () => {
  const definition = JSON.parse(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_inspection/return_inspection.json"
      ),
      "utf8"
    )
  );
  const order = definition.field_order;
  assert.ok(
    order.indexOf("transfer_progress_section") >
      order.indexOf("summary_section")
  );
  assert.ok(
    order.indexOf("transfer_summary") < order.indexOf("connections_tab")
  );
  assert.equal(
    definition.fields.find(
      (field) => field.fieldname === "transfer_progress_section"
    ).depends_on,
    "eval:doc.docstatus == 1"
  );
});

test("failed progress reads replace the loading message with a retry hint", async () => {
  const state = setup([]);
  state.frappe.call = async () => {
    throw new Error("offline");
  };
  const frm = progressForm();
  await state.actions.progress(frm);
  assert.ok(frm.html().includes("Refresh to retry"));
  assert.ok(!frm.html().includes("Loading"));
});

test("draft and cancelled inspections clear stale progress without fetching transfers", async () => {
  const state = setup([]);
  const frm = progressForm();
  for (const docstatus of [0, 2]) {
    frm.doc.docstatus = docstatus;
    await state.actions.progress(frm);
    assert.equal(frm.html(), "");
  }
  assert.equal(state.calls.length, 0);
});
