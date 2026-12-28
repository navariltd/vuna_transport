const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
  const vuna_transport = { DispatchPlanning: {} };
  const frappe = {
    provide() {},
    pages: { "dispatch-planning": {} },
    utils: {
      html2text: (html) =>
        html
          .replace(/<[^>]*>/g, "")
          .replaceAll("&lt;", "<")
          .replaceAll("&gt;", ">")
          .replaceAll("&quot;", '"')
          .replaceAll("&amp;", "&"),
    },
    msgprint() {
      throw Error("Unexpected blocking popup");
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
  const nodes = new Map();
  c.$root = {
    find(selector) {
      if (!nodes.has(selector))
        nodes.set(selector, {
          content: "",
          disabled: false,
          html(value) {
            this.content = value;
            return this;
          },
          prop(name, value) {
            this[name] = value;
            return this;
          },
        });
      return nodes.get(selector);
    },
  };
  c.escape = (value) =>
    String(value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll('"', "&quot;");
  c.customer_context = {
    order_field: "transport_demand",
    item_field: "transport_demand_item",
  };
  c.filters = { source_warehouse: { get_value: () => "Warehouse" } };
  c.selected_vehicle_category = () => null;
  c.render_demand = () => {};
  c.plan_evaluation_id = 1;
  c.allocations.set("ITEM", { delivery_order: "TD-1", allocated_quantity: 3 });
  return { c, frappe, nodes };
}

function validation(message, title = "Cannot bundle demands") {
  return {
    status: 417,
    responseJSON: {
      exc_type: "ValidationError",
      _server_messages: JSON.stringify([JSON.stringify({ message, title })]),
    },
  };
}

test("nested Frappe validation messages retain context, values and a next step inline", () => {
  const { c } = fixture();
  const html = c.error_message(
    validation(
      "Different zones.<br>TD-1: Eastern<br>TD-2: Nairobi<br>Bundle separately."
    )
  );
  for (const text of [
    "Cannot bundle demands",
    "TD-1: Eastern",
    "TD-2: Nairobi",
    "Bundle separately.",
    'role="alert"',
  ])
    assert.ok(html.includes(text));
  assert.doesNotMatch(html, /<br>|&lt;br/);
});

test("object messages, responseText and malformed responses are handled safely", () => {
  const { c } = fixture();
  const html = c.error_message({
    status: 417,
    responseText: JSON.stringify({
      exc_type: "ValidationError",
      _server_messages: [
        { message: "Item F61: selected 3 Carton; available 2 Carton." },
      ],
    }),
  });
  assert.match(html, /Item F61/);
  assert.match(
    c.error_message({ status: 417, responseText: "not JSON" }),
    /Planning could not continue/
  );
  assert.match(
    c.error_message({ status: 417, responseJSON: { _server_messages: "{" } }),
    /Planning could not continue/
  );
});

test("message titles and document values cannot inject HTML", () => {
  const { c } = fixture();
  const html = c.error_message(
    validation(
      "Document &lt;img src=x onerror=alert(1)&gt; is unavailable.",
      '<svg onload="alert(1)">Invalid</svg>'
    )
  );
  assert.doesNotMatch(html, /<img|<svg|<script/);
  assert.match(html, /&lt;img/);
});

test("unexpected server failures never expose traceback or database contents", () => {
  const { c } = fixture();
  for (const error of [
    { ...validation("SELECT secret FROM credentials"), status: 500 },
    {
      status: 417,
      responseJSON: {
        exc_type: "OperationalError",
        _server_messages: JSON.stringify([
          JSON.stringify({ message: "database secret" }),
        ]),
        exception: "Traceback private path",
      },
    },
  ]) {
    const html = c.error_message(error);
    assert.match(html, /administrator/);
    assert.doesNotMatch(html, /SELECT|secret|Traceback|private path/);
  }
});

test("connectivity, permission and expired-session failures have distinct guidance", () => {
  const { c } = fixture();
  assert.match(c.error_message({ status: 0 }), /Check your connection/);
  assert.match(c.error_message({ status: 504 }), /respond in time/);
  assert.match(c.error_message({ status: 403 }), /review your access/);
  assert.match(c.error_message({ status: 401 }), /Sign in again/);
});

test("failed creation displays an inline error and preserves selected quantities", async () => {
  const { c, nodes } = fixture();
  c.plan = { recommended_vehicle_category: "Truck" };
  c.call = async () => {
    throw validation(
      "TD-1 item F61: available 2 Carton. Reduce selected quantity."
    );
  };
  await c.create_load();
  assert.equal(c.allocations.get("ITEM").allocated_quantity, 3);
  assert.equal(c.plan, null);
  assert.equal(nodes.get(".btn-create-load").disabled, true);
  assert.match(nodes.get(".dp-plan-content").content, /available 2 Carton/);
});

test("failed detail fetch does not clear selections while applying a suggestion", async () => {
  const { c, nodes } = fixture();
  c.suggestions = [
    {
      allocations: [
        {
          transport_demand: "TD-2",
          transport_demand_item: "NEW",
          allocated_quantity: 8,
        },
      ],
    },
  ];
  c.ensure_details = async () => {
    throw validation("TD-2 is no longer available. Refresh planning.");
  };
  await c.use_suggestion({ currentTarget: {} });
  assert.equal(c.allocations.size, 1);
  assert.equal(c.allocations.get("ITEM").allocated_quantity, 3);
  assert.match(
    nodes.get(".dp-plan-content").content,
    /TD-2 is no longer available/
  );
});

test("planning RPCs request silent handling so inline validation does not also open a modal", async () => {
  const { c, frappe } = fixture();
  frappe.call = async (options) => {
    assert.equal(options.silent, true);
    return { message: {} };
  };
  await c.call("evaluate_manual_load_plan", {
    allocations: [...c.allocations.values()],
  });
});
