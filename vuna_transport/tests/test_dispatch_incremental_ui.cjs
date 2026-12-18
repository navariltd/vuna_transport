const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
  path.join(
    __dirname,
    "../vuna_transport/page/dispatch_planning/dispatch_planning.js"
  ),
  "utf8"
);

function fixture(tab = "customers", timers = { clearTimeout, setTimeout }) {
  const vuna_transport = { DispatchPlanning: {} };
  const frappe = {
    provide() {},
    pages: { "dispatch-planning": {} },
    router: { slug: () => "transport-demand" },
    datetime: { str_to_user: (v) => v || "" },
  };
  vm.runInNewContext(script, {
    frappe,
    vuna_transport,
    ...timers,
    flt: Number,
    __: (text, args = []) => text.replace(/\{(\d+)\}/g, (_, i) => args[i]),
  });
  const controller = Object.create(
    vuna_transport.DispatchPlanning.Controller.prototype
  );
  const nodes = new Map();
  const node = (selector) => {
    if (!nodes.has(selector))
      nodes.set(selector, {
        content: "",
        additions: [],
        length: 1,
        html(content) {
          this.content = content;
          return this;
        },
        append(content) {
          this.additions.push(content);
          return this;
        },
      });
    return nodes.get(selector);
  };
  Object.assign(controller, {
    active_planning_tab: tab,
    refresh_request_id: 1,
    page_length: 30,
    $root: { find: node },
    customer_context: { doctype: "Transport Demand" },
    filters: { source_warehouse: { get_value: () => "Store" } },
    get_filter_values: () => ({ company: "Company" }),
    get_configured_filter_values: () => ({}),
    get_native_filter_values: () => [],
    selected_vehicle_category: () => null,
    close_grouping_popover() {},
    schedule_incremental_check() {},
    schedule_plan_evaluation() {},
    render_plan() {},
    render_demand(names) {
      this.last_render = names;
    },
    clear_suggestions() {},
    loading: () => "Loading",
    escape: (v) => String(v ?? ""),
    number: String,
  });
  return {
    controller,
    frappe,
    node,
    prototype: vuna_transport.DispatchPlanning.Controller.prototype,
  };
}

test("customer batches append without dropping quantities, collapse state or plan", async () => {
  const { controller: c } = fixture();
  c.orders = [{ name: "A" }];
  c.details.A = { name: "A", items: [] };
  c.allocations.set("A-item", { delivery_order: "A", allocated_quantity: 7 });
  c.collapsed_orders = new Set(["A"]);
  c.plan = { total_stops: 1 };
  Object.assign(c.planning_state(), { next_start: 30, has_more: true });
  c.call = async (method, args) => {
    if (method === "get_planning_demand") {
      assert.equal(args.start, 30);
      return {
        orders: [{ name: "A" }, { name: "B" }],
        next_start: 60,
        has_more: true,
      };
    }
    assert.deepEqual(Array.from(args.delivery_order_names), ["B"]);
    return [{ name: "B", items: [] }];
  };
  await c.load_more();
  assert.deepEqual(
    c.orders.map((row) => row.name),
    ["A", "B"]
  );
  assert.deepEqual(Array.from(c.last_render), ["B"]);
  assert.equal(c.allocations.get("A-item").allocated_quantity, 7);
  assert.ok(c.collapsed_orders.has("A"));
  assert.equal(c.plan.total_stops, 1);
  assert.equal(c.planning_state().next_start, 60);
});

test("details failure preserves the cursor and retries the same batch", async () => {
  const { controller: c } = fixture();
  c.orders = [{ name: "A" }];
  Object.assign(c.planning_state(), { next_start: 30, has_more: true });
  let fail = true;
  c.call = async (method, args) => {
    if (method === "get_planning_demand") {
      assert.equal(args.start, 30);
      return { orders: [{ name: "B" }], next_start: 60, has_more: false };
    }
    if (fail) throw Error("offline");
    return [{ name: "B", items: [] }];
  };
  await c.load_more();
  assert.equal(c.planning_state().next_start, 30);
  assert.equal(c.orders.length, 1);
  assert.equal(c.planning_state().load_error, true);
  fail = false;
  await c.load_more();
  assert.equal(c.orders.length, 2);
  assert.equal(c.planning_state().has_more, false);
});

test("scroll requests are single-flight and late filter responses are discarded", async () => {
  const { controller: c } = fixture();
  Object.assign(c.planning_state(), { next_start: 30, has_more: true });
  let resolve;
  let requests = 0;
  c.call = () => {
    requests++;
    return new Promise((done) => {
      resolve = done;
    });
  };
  const pending = c.load_more();
  await c.load_more();
  assert.equal(requests, 1);
  c.refresh_request_id++;
  resolve({ orders: [{ name: "STALE" }], next_start: 60 });
  await pending;
  assert.equal(c.orders.length, 0);
});

for (const tab of ["depots", "suppliers"]) {
  test(`${tab} advance by scanned demands even when a batch has no available items`, async () => {
    const { controller: c, frappe } = fixture(tab);
    Object.assign(c.planning_state(), { next_start: 20, has_more: true });
    frappe.call = async ({ args }) => {
      assert.equal(args.start, 20);
      return { message: { items: [], next_start: 40, has_more: true } };
    };
    await c.load_more();
    assert.equal(c.planning_state().next_start, 40);
    assert.equal(c.planning_state().has_more, true);
  });

  test(`${tab} preserve earlier selections when later demands arrive`, async () => {
    const { controller: c, frappe } = fixture(tab);
    const first = {
      transport_demand: "A",
      transport_demand_item: "A-item",
      available_quantity: 8,
    };
    c[tab === "depots" ? "transfer_items" : "supplier_items"] = [first];
    c.set_movement_items(tab, [first]);
    c.allocations.set("A-item", { delivery_order: "A", allocated_quantity: 3 });
    Object.assign(c.planning_state(), { next_start: 20, has_more: true });
    frappe.call = async () => ({
      message: {
        items: [
          { ...first },
          {
            transport_demand: "B",
            transport_demand_item: "B-item",
            available_quantity: 5,
          },
        ],
        next_start: 40,
        has_more: false,
      },
    });
    await c.load_more();
    assert.equal(c.orders.length, 2);
    assert.equal(c.details.A.items.length, 1);
    assert.equal(c.allocations.get("A-item").allocated_quantity, 3);
    assert.deepEqual(Array.from(c.last_render), ["B"]);
  });
}

test("append rendering never replaces existing row inputs or scroll container", () => {
  const { controller: c, node, prototype } = fixture();
  c.orders = [
    { name: "A", customer_name: "A customer" },
    { name: "B", customer_name: "B customer" },
  ];
  c.order_selection_state = () => ({ checked: false });
  c.render_grouping_details = () => "";
  c.update_select_all_state = () => {};
  prototype.render_demand.call(c, ["B"]);
  const target = node(".dp-demand");
  assert.equal(target.content, "");
  assert.equal(target.additions.length, 1);
  assert.match(target.additions[0], /B customer/);
  assert.doesNotMatch(target.additions[0], /A customer/);
});

test("scroll loading stops on errors or exhausted results, with an explicit retry", () => {
  const { controller: c, node } = fixture();
  node(".dp-demand")[0] = {
    clientHeight: 400,
    scrollHeight: 600,
    scrollTop: 100,
  };
  let calls = 0;
  c.load_more = () => {
    calls++;
  };
  c.planning_state().has_more = true;
  c.maybe_load_more();
  assert.equal(calls, 1);
  c.planning_state().load_error = true;
  c.maybe_load_more();
  assert.equal(calls, 1);
  c.render_pagination();
  assert.match(node('[data-loading-tab="customers"]').content, /Retry/);
  c.planning_state().load_error = false;
  c.planning_state().has_more = false;
  c.maybe_load_more();
  assert.equal(calls, 1);
  assert.doesNotMatch(script, /btn-(?:supplier-|transfer-)?(?:prev|next)/);
});

test("filter changes request a refresh without clearing the working selection", () => {
  let refresh;
  const { controller: c } = fixture("customers", {
    clearTimeout() {},
    setTimeout(callback) {
      refresh = callback;
      return 1;
    },
  });
  c.load_configured_filters = () => {};
  c.refresh = (clearSelection) => assert.equal(clearSelection, false);
  c.filters_changed();
  assert.equal(typeof refresh, "function");
  refresh();
});

test("filter refresh preserves quantities across tabs and restores checks when a demand reappears", async () => {
  const { controller: c } = fixture();
  for (const tab of ["customers", "depots", "suppliers"])
    c.planning_state(tab).allocations.set(`${tab}-item`, {
      delivery_order: `${tab}-demand`,
      allocated_quantity: 3,
    });
  c.refresh_transfers = async () => {};
  c.refresh_suppliers = async () => {};
  c.render_pagination = () => {};
  let visible = false;
  c.call = async (method, args) => {
    if (method === "get_planning_demand") {
      assert.deepEqual(Array.from(args.selected_delivery_order_names), [
        "customers-demand",
      ]);
      return {
        orders: visible ? [{ name: "customers-demand" }] : [],
        has_more: false,
      };
    }
    return [
      {
        name: "customers-demand",
        items: [{ name: "customers-item", available_quantity: 10 }],
      },
    ];
  };
  await c.refresh(false, false);
  assert.equal(c.orders.length, 0);
  for (const tab of ["customers", "depots", "suppliers"])
    assert.equal(
      c.planning_state(tab).allocations.get(`${tab}-item`).allocated_quantity,
      3
    );
  visible = true;
  await c.refresh(false, false);
  assert.equal(c.order_selection_state("customers-demand").checked, true);
  assert.equal(c.allocations.get("customers-item").allocated_quantity, 3);
});

test("changing company clears selections from every planning tab", async () => {
  const { controller: c } = fixture();
  c.planning_company = "Previous Company";
  c.orders = [{ name: "old-demand" }];
  c.planning_state().next_start = 30;
  for (const tab of ["customers", "depots", "suppliers"])
    c.planning_state(tab).allocations.set("old-item", {
      delivery_order: "old-demand",
      allocated_quantity: 3,
    });
  c.refresh_transfers = async () => {};
  c.refresh_suppliers = async () => {};
  c.render_pagination = () => {};
  c.call = async (method, args) => {
    assert.equal(args.selected_delivery_order_names.length, 0);
    assert.equal(args.start, 0);
    return { orders: [], has_more: false };
  };
  await c.refresh(false, false, true);
  for (const tab of ["customers", "depots", "suppliers"])
    assert.equal(c.planning_state(tab).allocations.size, 0);
  assert.equal(c.planning_company, "Company");
  assert.equal(c.orders.length, 0);
});

for (const tab of ["depots", "suppliers"]) {
  test(`${tab} retain selected items hidden by a filter within the same demand`, () => {
    const { controller: c } = fixture(tab);
    const first = {
      transport_demand: "A",
      transport_demand_item: "A-first",
      available_quantity: 8,
    };
    const second = { ...first, transport_demand_item: "A-second" };
    c.set_movement_items(tab, [first, second]);
    c.allocations.set("A-first", {
      delivery_order: "A",
      allocated_quantity: 3,
    });
    c.allocations.set("A-second", {
      delivery_order: "A",
      allocated_quantity: 4,
    });
    c.set_movement_items(tab, [{ ...first, available_quantity: 2 }]);
    assert.equal(c.allocations.get("A-first").allocated_quantity, 2);
    assert.equal(c.allocations.get("A-second").allocated_quantity, 4);
    c.set_movement_items(tab, [first, second]);
    assert.equal(c.order_selection_state("A").checked, true);
  });
}
