const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");

function setup() {
  const state = {
    requests: [],
    messages: [],
    hidden: false,
    enabled: true,
    reloaded: false,
  };
  const vuna_transport = {};
  const frappe = {
    provide() {},
    utils: {
      escape_html: (text) =>
        text.replaceAll("<", "&lt;").replaceAll(">", "&gt;"),
    },
    msgprint: (message) => state.messages.push(message),
    show_alert: (message) => state.messages.push(message),
    confirm: (message, yes, no) => {
      state.confirmation = { message, yes, no };
    },
    call: async (request) => {
      state.requests.push(request);
      if (request.method.endsWith("get_deferral_context"))
        return {
          message: {
            can_defer: true,
            fingerprint: "STAMP",
            rows: [
              {
                load_item: "ROW1",
                customer_destination: "BKN — Meru",
                sales_order: "SO1",
                item_code: "MILK",
                planned_qty: 20,
                defer_qty: 0,
              },
              {
                load_item: "ROW2",
                customer_destination: "ABC — Nairobi",
                sales_order: "SO2",
                item_code: "MILK",
                planned_qty: 20,
                defer_qty: 0,
                blocked_reason: "Already submitted",
              },
            ],
          },
        };
      if (request.method.endsWith("preview_deferral"))
        return { message: { deleted_notes: ["DN-<unsafe>"] } };
      if (state.fail) throw new Error("Stale review");
      return { message: { deferred_rows: 1 } };
    },
    ui: {
      Dialog: class {
        constructor(options) {
          state.dialog = this;
          this.options = options;
          this.fields_dict = {
            items: {
              df: options.fields.find((field) => field.fieldname === "items"),
            },
          };
        }
        show() {}
        hide() {
          state.hidden = true;
        }
        disable_primary_action() {
          state.enabled = false;
        }
        enable_primary_action() {
          state.enabled = true;
        }
      },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/allocation_deferral.js"),
      "utf8"
    ),
    {
      frappe,
      vuna_transport,
      __: (text, args = []) =>
        text.replace(/\{(\d+)\}/g, (_, index) => args[index]),
    }
  );
  state.actions = vuna_transport.allocation_deferral;
  state.frm = {
    doc: { name: "VA" },
    is_dirty: () => false,
    reload_doc: async () => {
      state.reloaded = true;
    },
  };
  return state;
}

test("dirty allocations do not open a stale selection dialog", async () => {
  const state = setup();
  state.frm.is_dirty = () => true;
  await state.actions.open(state.frm);
  assert.equal(state.requests.length, 0);
  assert.match(state.messages[0], /Save the allocation/);
});

test("table distinguishes exact orders and hides rows that cannot be deferred", async () => {
  const state = setup();
  await state.actions.open(state.frm);
  const table = state.dialog.fields_dict.items.df;
  assert.equal(table.data.length, 1);
  assert.equal(table.data[0].sales_order, "SO1");
  assert.ok(table.cannot_add_rows && table.cannot_delete_rows);
  for (const key of [
    "customer_destination",
    "sales_order",
    "item_code",
    "planned_qty",
    "uom",
  ])
    assert.equal(
      table.fields.find((field) => field.fieldname === key).read_only,
      1
    );
  assert.ok(
    !table.fields.find((field) => field.fieldname === "defer_qty").read_only
  );
});

test("preview names empty drafts and confirmation precedes any mutation", async () => {
  const state = setup();
  await state.actions.open(state.frm);
  state.dialog.fields_dict.items.df.data[0].defer_qty = 5;
  await state.dialog.options.primary_action({ reason: "Production delay" });
  assert.equal(state.requests.length, 2);
  assert.match(state.requests[1].method, /preview_deferral$/);
  assert.match(state.confirmation.message, /DN-&lt;unsafe&gt;/);
  assert.ok(!state.confirmation.message.includes("DN-<unsafe>"));
  await state.confirmation.yes();
  const request = state.requests[2];
  assert.match(request.method, /defer_items$/);
  assert.equal(request.type, "POST");
  assert.equal(request.args.expected_fingerprint, "STAMP");
  assert.equal(request.args.rows[0].load_item, "ROW1");
  assert.equal(request.args.rows[0].defer_qty, 5);
  assert.equal(request.args.delete_empty_notes, true);
  assert.ok(state.hidden && state.reloaded);
});

test("declining confirmation leaves the document unchanged and permits another review", async () => {
  const state = setup();
  await state.actions.open(state.frm);
  state.dialog.fields_dict.items.df.data[0].defer_qty = 5;
  await state.dialog.options.primary_action({ reason: "Production delay" });
  state.confirmation.no();
  assert.equal(state.requests.length, 2);
  assert.ok(state.enabled && !state.hidden && !state.reloaded);
});

test("failed application retains entered quantities and re-enables the action", async () => {
  const state = setup();
  await state.actions.open(state.frm);
  state.dialog.fields_dict.items.df.data[0].defer_qty = 5;
  await state.dialog.options.primary_action({ reason: "Production delay" });
  state.fail = true;
  await assert.rejects(state.confirmation.yes(), /Stale review/);
  assert.ok(state.enabled && !state.hidden && !state.reloaded);
  assert.equal(state.dialog.fields_dict.items.df.data[0].defer_qty, 5);
});
