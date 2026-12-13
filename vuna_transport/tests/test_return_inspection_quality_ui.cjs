const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "../vuna_transport/doctype");
const script = fs.readFileSync(
  path.join(root, "return_inspection/return_inspection.js"),
  "utf8"
);
const definition = (name) =>
  JSON.parse(fs.readFileSync(path.join(root, name, name + ".json"), "utf8"));

function form() {
  const handlers = {};
  const queries = [];
  const buttons = [];
  const frappe = {
    ui: {
      form: {
        on: (kind, events, handler) => {
          handlers[kind] ||= {};
          if (typeof events === "string") handlers[kind][events] = handler;
          else Object.assign(handlers[kind], events);
        },
      },
    },
  };
  vm.runInNewContext(script, { frappe, flt: Number, __: (value) => value });
  const frm = {
    doc: { docstatus: 0, results: [] },
    set_query: (...args) => queries.push(args[0]),
    toggle_display() {},
    set_df_property() {},
    get_field: () => null,
    add_custom_button: (label) => buttons.push(label),
  };
  return { handlers: handlers["Return Inspection"], frm, queries, buttons };
}

test("setup no longer exposes a Quality Inspection picker", () => {
  const state = form();
  state.handlers.setup(state.frm);
  assert.ok(!state.queries.includes("quality_inspection"));
  assert.ok(state.queries.includes("item_code"));
  assert.ok(state.queries.includes("target_warehouse"));
});

test("draft inspection has no separate QI creation action or settings fetch", () => {
  const state = form();
  state.handlers.refresh(state.frm);
  assert.deepEqual(state.buttons, []);
  assert.equal(state.handlers.onload, undefined);
  assert.ok(!script.includes("create_quality_inspections"));
  assert.ok(
    !script.includes("require_quality_inspection_for_return_inspection")
  );
});

test("inspection submission does not require a transfer destination in advance", () => {
  const state = form();
  assert.equal(state.handlers.before_submit, undefined);
  const field = definition("return_inspection_result").fields.find(
    (row) => row.fieldname === "target_warehouse"
  );
  assert.ok(!field.reqd && !field.mandatory_depends_on);
});

test("inspection cancellation skips request navigation backlinks, not Stock Entries", () => {
  const state = form();
  state.frm.ignore_doctypes_on_cancel_all = ["Serial and Batch Bundle"];
  state.handlers.refresh(state.frm);
  state.handlers.refresh(state.frm);
  assert.deepEqual(Array.from(state.frm.ignore_doctypes_on_cancel_all), [
    "Serial and Batch Bundle",
    "Return Request",
  ]);
  assert.ok(!state.frm.ignore_doctypes_on_cancel_all.includes("Stock Entry"));
});

test("old requirement flags and QI references are hidden read-only audit fields", () => {
  for (const [kind, name] of [
    ["return_inspection", "inspection_required"],
    ["return_inspection_result", "quality_inspection"],
    ["transport_settings", "require_quality_inspection_for_return_inspection"],
  ]) {
    const field = definition(kind).fields.find((row) => row.fieldname === name);
    assert.equal(field.hidden, 1);
    assert.equal(field.read_only, 1);
    assert.ok(
      !field.reqd && !field.mandatory_depends_on && !field.in_list_view
    );
  }
});

test("inspection results remain the editable quality decision", () => {
  const fields = definition("return_inspection_result").fields;
  for (const name of [
    "result",
    "inspection_qty",
    "reason",
    "target_warehouse",
  ]) {
    const field = fields.find((row) => row.fieldname === name);
    assert.ok(field && !field.hidden && !field.read_only);
  }
});

test("dashboard retains disposition without advertising another inspection", () => {
  const dashboard = fs.readFileSync(
    path.join(root, "return_inspection/return_inspection_dashboard.py"),
    "utf8"
  );
  assert.ok(!dashboard.includes('"Quality Inspection"'));
  assert.ok(dashboard.includes('"Stock Entry"'));
});
