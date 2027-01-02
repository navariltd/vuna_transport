const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
  const vuna_transport = { DispatchPlanning: {} };
  const alerts = [];
  const frappe = {
    provide() {},
    pages: { "dispatch-planning": {} },
    show_alert: (alert) => alerts.push(alert),
    set_route() {
      throw Error("Bundling should stay in planning");
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/page/dispatch_planning/dispatch_planning.js"
      ),
      "utf8"
    ),
    {
      frappe,
      vuna_transport,
      clearTimeout,
      setTimeout,
      cint: Number,
      __: (text) => text,
      $: () => ({ data: () => 0 }),
    }
  );
  const c = Object.create(vuna_transport.DispatchPlanning.Controller.prototype);
  const node = {
    prop() {
      return this;
    },
    text() {
      return this;
    },
    each() {
      return this;
    },
  };
  Object.assign(c, {
    $root: { find: () => node },
    plan: { recommended_vehicle_category: "Van" },
    customer_context: {
      order_field: "transport_demand",
      item_field: "transport_demand_item",
    },
    selected_vehicle_category: () => null,
    plan_evaluation_id: 1,
    cost_request_id: 1,
    filters: { company: { df: {}, refresh() {} } },
    show_plan_error(error) {
      throw error;
    },
    suggestions: [{}],
  });
  c.allocations.set("ITEM", {
    delivery_order: "TD",
    delivery_order_item: "ITEM",
    allocated_quantity: 100,
  });
  return { c, frappe, alerts };
}

test("successful bundling clears all tabs and reloads live balances without navigating away", async () => {
  const { c, alerts } = fixture();
  c.planning_state("depots").allocations.set("OTHER", {
    allocated_quantity: 2,
  });
  let refreshes = 0;
  c.refresh = async (clear) => {
    assert.equal(clear, true);
    assert.equal(c.saving_plan, false);
    for (const state of Object.values(c.planning_states))
      state.allocations.clear();
    c.plan = null;
    refreshes++;
  };
  c.call = async (method, args) => {
    assert.equal(method, "create_delivery_load_from_plan");
    assert.equal(args.allocations[0].allocated_quantity, 100);
    assert.equal(c.saving_plan, true);
    return "TL-NEW";
  };
  await c.create_load();
  assert.equal(refreshes, 1);
  assert.equal(alerts.length, 1);
  assert.equal(c.allocations.size, 0);
  assert.equal(c.planning_state("depots").allocations.size, 0);
  assert.equal(c.plan, null);
});

test("creation failure preserves working quantities and permits retry", async () => {
  const { c } = fixture();
  c.call = async () => {
    throw Error("Quantity changed");
  };
  c.show_plan_error = (error) => {
    assert.equal(error.message, "Quantity changed");
  };
  c.refresh = () => {
    throw Error("Must not discard a failed plan");
  };
  await c.create_load();
  assert.equal(c.allocations.get("ITEM").allocated_quantity, 100);
  assert.equal(c.saving_plan, false);
});

test("double clicks and automatic evaluation cannot run while a bundle is saving", async () => {
  const { c } = fixture();
  c.saving_plan = true;
  c.call = () => {
    throw Error("Unexpected RPC");
  };
  await c.create_load();
  await c.evaluate_plan();
  c.schedule_plan_evaluation();
  assert.equal(c.plan_evaluation_timer, undefined);
});

test("draft save submits canonical rows and the original modification token", async () => {
  const { c, frappe } = fixture();
  c.editing_load = "TL-EXISTING";
  c.edit_modified = "original timestamp";
  let saved = false;
  frappe.call = async ({ method, args, type }) => {
    assert.match(method, /save_draft_plan$/);
    assert.equal(type, "POST");
    assert.equal(args.transport_load, "TL-EXISTING");
    assert.equal(args.modified, "original timestamp");
    assert.equal(args.allocations[0].transport_demand_item, "ITEM");
    assert.equal(args.allocations[0].delivery_order_item, undefined);
    saved = true;
    return { message: "TL-EXISTING" };
  };
  c.refresh = async (clear) => assert.equal(clear, true);
  await c.create_load();
  assert.equal(saved, true);
  assert.equal(c.editing_load, null);
});

test("suggested bundles also reset after successful creation", async () => {
  const { c, frappe } = fixture();
  frappe.call = async ({ method }) => {
    assert.match(method, /create_delivery_load_from_suggestion$/);
    return { message: "TL-SUGGESTED" };
  };
  let reset = false;
  c.refresh = async (clear) => {
    reset = clear;
  };
  await c.create_from_suggestion({});
  assert.equal(reset, true);
  assert.equal(c.saving_plan, false);
});

test("opening a draft restores its rows into the right tab before evaluating anything", async () => {
  const { c, frappe } = fixture();
  const field = { df: {}, async set_value() {}, refresh() {} };
  c.filters = { company: field, source_warehouse: field };
  c.vehicle_category = field;
  c.switch_planning_tab = (tab) => {
    c.active_planning_tab = tab;
  };
  frappe.call = async () => ({
    message: {
      name: "TL-DRAFT",
      modified: "original",
      company: "Company",
      movement_type: "Warehouse Transfer",
      allocations: [
        {
          delivery_order: "TRANSFER",
          delivery_order_item: "TRANSFER-ITEM",
          allocated_quantity: 4,
        },
      ],
      movement_items: [],
    },
  });
  let refreshed = false;
  c.refresh = async () => {
    assert.equal(c.opening_plan, false);
    assert.equal(c.active_planning_tab, "depots");
    assert.equal(c.allocations.size, 1);
    assert.equal(c.allocations.get("TRANSFER-ITEM").allocated_quantity, 4);
    assert.equal(c.planning_state("customers").allocations.size, 0);
    refreshed = true;
  };
  await c.open_draft_load("TL-DRAFT");
  assert.equal(refreshed, true);
  assert.equal(c.edit_modified, "original");
});
