const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = path.join(
  __dirname,
  "../vuna_transport/doctype/return_request/return_request.js"
);

function sourceFixture() {
  const events = {};
  const row = { document_type: "Delivery Note", source_document: "DN1" };
  const calls = [];
  const frappe = {
    ui: {
      form: {
        on: (kind, handlers) => {
          events[kind] = handlers;
        },
      },
    },
    get_doc: () => row,
    model: {
      set_value: async (cdt, cdn, values) => Object.assign(row, values),
    },
    call: async (options) => {
      calls.push(options);
      return { message: { shipping_address: "Meru", pickup_address: "Meru" } };
    },
  };
  const context = { frappe, __: (text) => text };
  vm.runInNewContext(fs.readFileSync(script, "utf8"), context);
  const frm = {
    doc: {
      docstatus: 0,
      return_context: "Customer",
      customer: "Customer",
      company: "Company",
    },
    toggle_display() {},
  };
  return {
    events,
    row,
    frappe,
    frm,
    calls,
    change: () =>
      events["Return Request Source"].source_document(
        frm,
        "Return Request Source",
        "ROW"
      ),
  };
}

test("selecting a customer source fetches its shipping address into that source row", async () => {
  const state = sourceFixture();
  await state.change();
  assert.equal(state.row.pickup_address, "Meru");
  assert.equal(state.row.shipping_address, "Meru");
  assert.equal(state.calls[0].args.source_document, "DN1");
  assert.equal(state.calls[0].args.customer, "Customer");
  assert.equal(state.calls[0].type, "GET");
});

test("late source lookups cannot overwrite another source or a deliberate pickup override", async () => {
  const state = sourceFixture();
  const pending = [];
  state.frappe.call = () => new Promise((resolve) => pending.push(resolve));
  const first = state.change();
  await new Promise(setImmediate);
  state.row.source_document = "DN2";
  const second = state.change();
  await new Promise(setImmediate);
  pending[0]({ message: { shipping_address: "Meru", pickup_address: "Meru" } });
  await first;
  assert.notEqual(state.row.pickup_address, "Meru");
  state.row.pickup_address = "Customer Hub";
  pending[1]({
    message: { shipping_address: "Kisii", pickup_address: "Kisii" },
  });
  await second;
  assert.equal(state.row.shipping_address, "Kisii");
  assert.equal(state.row.pickup_address, "Customer Hub");
});

test("depot source changes clear customer addresses without making customer address requests", async () => {
  const state = sourceFixture();
  state.frm.doc.return_context = "Depot";
  state.row.document_type = "Stock Entry";
  state.row.pickup_address = "Old Customer";
  await state.change();
  assert.equal(state.row.pickup_address, null);
  assert.equal(state.calls.length, 0);
});

test("pickup location is editable per source and the obsolete header is hidden", () => {
  const root = path.join(__dirname, "../vuna_transport/doctype");
  const source = JSON.parse(
    fs.readFileSync(
      path.join(root, "return_request_source/return_request_source.json")
    )
  );
  const request = JSON.parse(
    fs.readFileSync(path.join(root, "return_request/return_request.json"))
  );
  assert.equal(
    source.fields.find((field) => field.fieldname === "pickup_address")
      .in_list_view,
    1
  );
  assert.ok(
    !source.fields.find((field) => field.fieldname === "pickup_address")
      .read_only
  );
  assert.equal(
    source.fields.find((field) => field.fieldname === "shipping_address")
      .read_only,
    1
  );
  assert.equal(
    request.fields.find((field) => field.fieldname === "pickup_address").hidden,
    1
  );
});

function dialogFixture() {
  let dialog;
  const calls = [];
  const messages = [];
  const context = {
    __: (text) => text,
    vuna_transport: { return_pickups: {} },
    frappe: {
      provide() {},
      show_alert() {},
      msgprint: (message) => messages.push(message),
      call: async (options) => {
        calls.push(options);
        return {
          message: options.method.endsWith("get_pickup_assignment_plan")
            ? [{ pickup_address: "Meru" }, { pickup_address: "Kisii" }]
            : ["TASK"],
        };
      },
      ui: {
        Dialog: class {
          constructor(config) {
            this.config = config;
            this.fields_dict = {
              pickups: {
                df: { data: [] },
                grid: {
                  refresh() {},
                  get_selected_children: () =>
                    this.fields_dict.pickups.df.data.filter(
                      (row) => row.__checked
                    ),
                },
              },
            };
            dialog = this;
          }
          show() {}
          hide() {}
          disable_primary_action() {
            this.disabled = true;
          }
          enable_primary_action() {
            this.disabled = false;
          }
          get_value() {
            return this.trip;
          }
          set_df_property() {}
        },
      },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/return_pickup_assignment.js"),
      "utf8"
    ),
    context
  );
  const frm = {
    doc: { name: "RR" },
    is_dirty: () => false,
    reload_doc: async () => {},
  };
  context.vuna_transport.return_pickups.show(frm);
  return { context, dialog, calls, messages };
}

test("assignment submits only checked addresses, not client-supplied item quantities or stop identities", async () => {
  const state = dialogFixture();
  state.dialog.trip = "TRIP";
  await state.dialog.config.fields[0].onchange();
  assert.equal(state.calls[0].type, "GET");
  assert.equal(state.dialog.fields_dict.pickups.df.data.length, 2);
  state.dialog.fields_dict.pickups.df.data[1].__checked = false;
  await state.dialog.config.primary_action({ delivery_trip: "TRIP" });
  const args = state.calls.at(-1).args;
  assert.deepEqual(Array.from(args.pickup_addresses), ["Meru"]);
  assert.equal(args.items, undefined);
  assert.equal(args.delivery_stop, undefined);
});

test("assignment refuses an empty selection and stale trip responses cannot replace the current plan", async () => {
  const state = dialogFixture();
  const pending = [];
  state.context.frappe.call = () =>
    new Promise((resolve) => pending.push(resolve));
  state.dialog.trip = "OLD";
  const first = state.dialog.config.fields[0].onchange();
  state.dialog.trip = "NEW";
  const second = state.dialog.config.fields[0].onchange();
  pending[1]({ message: [{ pickup_address: "Kisii" }] });
  await second;
  pending[0]({ message: [{ pickup_address: "Meru" }] });
  await first;
  assert.equal(
    state.dialog.fields_dict.pickups.df.data[0].pickup_address,
    "Kisii"
  );
  state.dialog.fields_dict.pickups.df.data[0].__checked = false;
  await state.dialog.config.primary_action({ delivery_trip: "NEW" });
  assert.match(state.messages.at(-1), /Select at least one pickup/);
});
