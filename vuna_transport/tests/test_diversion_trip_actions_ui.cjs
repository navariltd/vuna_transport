const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture(depot = false) {
  const state = {
    buttons: new Map(),
    calls: [],
    routes: [],
    messages: [],
    confirmations: [],
    dirty: false,
    readable: true,
    writable: true,
    diversion: {
      name: "SD",
      docstatus: 1,
      status: "Approved",
      destination_type: depot ? "Depot" : "Customer",
      onward_delivery_note: "ONWARD",
      stock_entry: "ONWARD",
      delivery_trip: "ORIGINAL-TRIP",
    },
    trip: { name: "ORIGINAL-TRIP", status: "In Transit" },
  };
  const context = {
    vuna_transport: { diversion: {} },
    __: (message) => message,
    frappe: {
      provide() {},
      model: {
        can_read: () => state.readable,
        can_write: () => state.writable,
      },
      db: {
        get_doc: async () => state.diversion,
        get_value: async () => ({ message: state.trip }),
      },
      call: async (options) => {
        state.calls.push(options);
        if (
          (state.trip.status === "Completed" ||
            state.trip.vuna_actual_completion) &&
          !options.args.confirm_reopen
        ) {
          return {
            message: { requires_confirmation: true, trip: state.trip.name },
          };
        }
        if (options.args.confirm_reopen) {
          state.trip.status = "In Transit";
          state.trip.vuna_actual_completion = null;
        }
        return { message: "TASK" };
      },
      confirm: (_message, action) => state.confirmations.push(action),
      msgprint: (message) => state.messages.push(message),
      set_route: (...args) => state.routes.push(args),
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/shipment_diversion_trip_actions.js"),
      "utf8"
    ),
    context
  );
  state.frm = {
    doc: {
      name: "ONWARD",
      doctype: depot ? "Stock Entry" : "Delivery Note",
      docstatus: depot ? 0 : 1,
      purpose: "Material Transfer",
      vuna_shipment_diversion: "SD",
    },
    is_new: () => false,
    is_dirty: () => state.dirty,
    add_custom_button: (label, action) => state.buttons.set(label, action),
    remove_custom_button: (label) => state.buttons.delete(label),
  };
  state.refresh = () =>
    context.vuna_transport.diversion.add_trip_actions(state.frm);
  state.context = context;
  return state;
}

test("both form refresh handlers load the shared action and diversion notes hide the standalone trip action", async () => {
  for (const depot of [false, true]) {
    const state = fixture(depot);
    const handlers = {};
    const removed = [];
    state.context.frappe.ui = {
      form: {
        on: (kind, events) => {
          handlers[kind] = events;
        },
      },
    };
    state.context.frappe.model.can_create = () => false;
    state.context.frappe.require = async (asset) => {
      assert.equal(
        asset,
        "/assets/vuna_transport/js/shipment_diversion_trip_actions.js"
      );
    };
    state.context.setTimeout = (action) => action();
    state.frm.remove_custom_button = (...args) => removed.push(args);
    const file = depot ? "return_pickup_stock_entry.js" : "delivery_note.js";
    vm.runInNewContext(
      fs.readFileSync(path.join(__dirname, "../public/js", file), "utf8"),
      state.context
    );
    await handlers[depot ? "Stock Entry" : "Delivery Note"].refresh(state.frm);
    await new Promise(setImmediate);
    assert.equal(state.buttons.has("Add to Trip"), true);
    if (!depot)
      assert.ok(
        removed.some(
          ([label, group]) => label === "Delivery Trip" && group === "Create"
        )
      );
  }
});

test("onward notes and draft depot entries assign through the existing diversion API", async () => {
  for (const depot of [false, true]) {
    const state = fixture(depot);
    await state.refresh();
    await state.buttons.get("Add to Trip")();
    assert.equal(state.calls.length, 1);
    assert.ok(state.calls[0].method.endsWith(".assign_diversion_to_trip"));
    assert.equal(state.calls[0].args.shipment_diversion, "SD");
    assert.equal(state.calls[0].type, "POST");
    assert.deepEqual(state.routes[0], [
      "Form",
      "Delivery Trip",
      "ORIGINAL-TRIP",
    ]);
  }
});

test("returns, unsaved or unrelated vouchers and incorrect posting states do not offer assignment", async () => {
  for (const [depot, changes] of [
    [false, { is_return: 1 }],
    [false, { docstatus: 0 }],
    [false, { docstatus: 2 }],
    [false, { vuna_shipment_diversion: null }],
    [false, { name: "FOREIGN" }],
    [true, { docstatus: 1 }],
    [true, { add_to_transit: 1 }],
    [true, { purpose: "Material Receipt" }],
  ]) {
    const state = fixture(depot);
    Object.assign(state.frm.doc, changes);
    await state.refresh();
    assert.equal(state.buttons.size, 0);
  }
  const state = fixture();
  state.frm.is_new = () => true;
  await state.refresh();
  assert.equal(state.buttons.size, 0);
});

test("one Add to Trip action requests confirmation then reopens and assigns together", async () => {
  const state = fixture();
  state.trip.status = "Completed";
  await state.refresh();
  assert.equal(state.buttons.size, 1);
  assert.equal(state.buttons.has("Resume Original Trip"), false);
  await state.buttons.get("Add to Trip")();
  assert.equal(state.calls.length, 1);
  assert.equal(state.confirmations.length, 1);
  assert.equal(state.routes.length, 0);
  await state.confirmations[0]();
  assert.ok(state.calls[1].method.endsWith(".assign_diversion_to_trip"));
  assert.equal(state.calls[1].args.confirm_reopen, true);
  assert.equal(state.routes[0][2], "ORIGINAL-TRIP");
});

test("already assigned documents do not offer assignment or reference-only Actions", async () => {
  const state = fixture();
  state.diversion.execution_task = "TASK";
  await state.refresh();
  assert.equal(state.buttons.size, 0);
  assert.equal(state.calls.length, 0);
});

test("dirty edits and server-side review failures never report or navigate as assigned", async () => {
  const state = fixture();
  await state.refresh();
  state.dirty = true;
  await state.buttons.get("Add to Trip")();
  assert.equal(state.calls.length, 0);
  assert.match(state.messages[0], /Save your changes/);
  state.dirty = false;
  state.context.frappe.call = async () => {
    throw new Error("Redelivery review required");
  };
  await assert.rejects(state.buttons.get("Add to Trip")(), /review required/);
  assert.equal(state.routes.length, 0);
  assert.equal(state.frm._diversion_trip_action_busy, false);
});

test("permission restrictions, unapproved diversions and cancelled trips hide assignment", async () => {
  for (const setup of [
    (state) => {
      state.readable = false;
    },
    (state) => {
      state.writable = false;
    },
    (state) => {
      state.diversion.docstatus = 0;
    },
    (state) => {
      state.diversion.status = "Needs Review";
    },
    (state) => {
      state.trip.status = "Cancelled";
    },
  ]) {
    const state = fixture();
    setup(state);
    await state.refresh();
    assert.equal(state.buttons.size, 0);
  }
});

test("late diversion lookups cannot add actions to a different document", async () => {
  const state = fixture();
  let resolve;
  state.context.frappe.db.get_doc = () =>
    new Promise((done) => {
      resolve = done;
    });
  const refresh = state.refresh();
  state.frm.doc.name = "ANOTHER-NOTE";
  resolve(state.diversion);
  await refresh;
  assert.equal(state.buttons.size, 0);
});
