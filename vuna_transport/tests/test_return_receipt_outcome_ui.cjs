const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
  const calls = [];
  const dialogs = [];
  let reloads = 0;
  const context = {
    vuna_transport: { return_receipts: {} },
    __: (text) => text,
    frappe: {
      provide() {},
      msgprint() {},
      utils: { escape_html: (text) => text, get_random: () => "retry-safe-id" },
      call: async (request) => {
        calls.push(request);
        return {
          message:
            request.type === "GET"
              ? {
                  warehouse: "Returns",
                  items: [
                    {
                      name: "RRI-1",
                      item_code: "MILK",
                      item_name: "Milk",
                      source_document: "DN-1",
                      uom: "Pcs",
                      undecided_qty: 10,
                    },
                    {
                      name: "RRI-2",
                      item_code: "YOGHURT",
                      item_name: "Yoghurt",
                      source_document: "DN-2",
                      uom: "Carton",
                      undecided_qty: 5,
                    },
                    {
                      name: "RRI-3",
                      item_code: "DONE",
                      item_name: "Already decided",
                      source_document: "DN-3",
                      uom: "Pcs",
                      undecided_qty: 0,
                    },
                  ],
                }
              : "OUT-1",
        };
      },
      ui: {
        Dialog: class {
          constructor(config) {
            this.config = config;
            this.values = {};
            this.fields_dict = { summary: { $wrapper: { html() {} } } };
            dialogs.push(this);
          }
          show() {}
          hide() {
            this.hidden = true;
          }
          disable_primary_action() {}
          enable_primary_action() {}
          get_value(name) {
            return this.values[name];
          }
          async set_values(values) {
            Object.assign(this.values, values);
          }
          async set_value(name, value) {
            this.values[name] = value;
          }
        },
      },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/return_receipt_outcomes.js"),
      "utf8"
    ),
    context
  );
  const frm = {
    doc: {
      name: "RR-1",
      receipt_outcomes: [
        {
          name: "OUT-1",
          item_code: "MILK",
          received_qty: 6,
          refused_qty: 4,
          uom: "Pcs",
          status: "Recorded",
        },
      ],
    },
    is_dirty: () => false,
    reload_doc: async () => {
      reloads++;
    },
  };
  return { context, frm, calls, dialogs, reloads: () => reloads };
}

test("receipt table shows every undecided item with its source, units and editable quantities", async () => {
  const f = fixture();
  await f.context.vuna_transport.return_receipts.record(f.frm);
  const dialog = f.dialogs[0];
  const table = dialog.config.fields.find(
    (field) => field.fieldname === "items"
  );
  assert.equal(f.calls[0].type, "GET");
  assert.equal(dialog.config.size, "extra-large");
  assert.equal(table.fieldtype, "Table");
  assert.equal(table.cannot_add_rows, true);
  assert.equal(table.cannot_delete_rows, true);
  assert.notEqual(table.in_place_edit, true); // Expanded rows must remain available for refusal details.
  assert.equal(table.data.length, 2);
  assert.equal(table.data[0].return_request_item, "RRI-1");
  assert.equal(table.data[0].received_qty, 10);
  assert.equal(table.data[0].refused_qty, 0);
  assert.equal(table.data[0].uom, "Pcs");
  assert.equal(table.data[1].source_document, "DN-2");
  assert.equal(table.data[1].uom, "Carton");
  assert.equal(
    table.fields.find((field) => field.fieldname === "source_document")
      .read_only,
    1
  );
  assert.equal(
    table.fields.find((field) => field.fieldname === "received_qty").read_only,
    undefined
  );
});

test("recording sends all item decisions in one batch without trusting warehouse or display fields", async () => {
  const f = fixture();
  await f.context.vuna_transport.return_receipts.record(f.frm);
  const dialog = f.dialogs[0];
  const table = dialog.config.fields.find(
    (field) => field.fieldname === "items"
  );
  const rows = table.data.map((row) => ({ ...row }));
  Object.assign(rows[0], {
    received_qty: 6,
    refused_qty: 4,
    reason: "Wrong Item",
    custody: "Customer",
    custodian: "Customer desk",
    item_code: "UNTRUSTED",
  });
  await dialog.config.primary_action({
    items: rows,
    warehouse: "Untrusted warehouse",
  });
  const request = f.calls[1];
  const decisions = JSON.parse(request.args.items);
  assert.equal(request.type, "POST");
  assert.match(request.method, /\.record_receipt_outcomes$/);
  assert.equal(decisions.length, 2);
  assert.equal(decisions[0].received_qty, 6);
  assert.equal(decisions[0].refused_qty, 4);
  assert.equal(decisions[1].return_request_item, "RRI-2");
  assert.equal(decisions[1].received_qty, 5);
  assert.equal(decisions[0].item_code, undefined);
  assert.equal(request.args.return_request, "RR-1");
  assert.equal(request.args.warehouse, undefined);
  assert.equal(request.args.request_id, "retry-safe-id");
  assert.equal(f.reloads(), 1);
  assert.equal(dialog.hidden, true);
});

test("items with both quantities zero can be left for a later receipt", async () => {
  const f = fixture();
  await f.context.vuna_transport.return_receipts.record(f.frm);
  const dialog = f.dialogs[0];
  const rows = dialog.config.fields
    .find((field) => field.fieldname === "items")
    .data.map((row) => ({ ...row }));
  rows[1].received_qty = 0;
  await dialog.config.primary_action({ items: rows });
  const decisions = JSON.parse(f.calls[1].args.items);
  assert.equal(decisions.length, 1);
  assert.equal(decisions[0].return_request_item, "RRI-1");
});

test("invalid quantities or missing refusal details keep the table open without saving any rows", async () => {
  const f = fixture();
  await f.context.vuna_transport.return_receipts.record(f.frm);
  const dialog = f.dialogs[0];
  const original = dialog.config.fields.find(
    (field) => field.fieldname === "items"
  ).data;
  for (const changes of [
    { received_qty: 11 },
    { received_qty: -1 },
    { received_qty: 6, refused_qty: 4 },
  ]) {
    const rows = original.map((row) => ({ ...row }));
    Object.assign(rows[0], changes);
    await dialog.config.primary_action({ items: rows });
    assert.equal(f.calls.length, 1);
    assert.equal(dialog.hidden, undefined);
  }
});

test("dirty return edits cannot be bypassed by opening a receipt dialog", async () => {
  const f = fixture();
  f.frm.is_dirty = () => true;
  await f.context.vuna_transport.return_receipts.record(f.frm);
  await f.context.vuna_transport.return_receipts.review(f.frm);
  assert.equal(f.calls.length, 0);
  assert.equal(f.dialogs.length, 0);
});

test("declining refused goods sends an explicit final-custody confirmation", async () => {
  const f = fixture();
  await f.context.vuna_transport.return_receipts.review(f.frm);
  const dialog = f.dialogs[0];
  const values = {
    outcome: "OUT-1",
    action: "Return Declined",
    remarks: "Return not eligible",
    custody: "Customer",
    custodian: "Customer desk",
    custody_confirmed: 1,
  };
  await dialog.config.primary_action(values);
  assert.equal(f.calls[0].args.custody_confirmed, 1);
  assert.match(f.calls[0].method, /\.review_receipt_outcome$/);
  const custody = dialog.config.fields.find(
    (field) => field.fieldname === "custody"
  );
  assert.equal(custody.options.includes("Vehicle"), false);
});

test("review choices exclude manager-only or stock-blocked actions using server availability", async () => {
  const f = fixture();
  f.frm.doc.__onload = {
    return_actions: { review_outcomes: { "OUT-1": ["Cancel"] } },
  };
  await f.context.vuna_transport.return_receipts.review(f.frm);
  const action = f.dialogs[0].config.fields.find(
    (field) => field.fieldname === "action"
  );
  assert.deepEqual(
    Array.from(action.options, (option) => option.value),
    ["Cancel"]
  );
});
