const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "../vuna_transport/doctype/return_request");
const schema = JSON.parse(
  fs.readFileSync(path.join(root, "return_request.json"), "utf8")
);
const context = { frappe: { listview_settings: {} }, __: (value) => value };
vm.runInNewContext(
  fs.readFileSync(path.join(root, "return_request_list.js"), "utf8"),
  context
);
const settings = context.frappe.listview_settings["Return Request"];

test("submitted return indicators show the downstream stage, never generic Submitted", () => {
  const statuses = schema.fields
    .find((field) => field.fieldname === "status")
    .options.split("\n");
  for (const status of statuses) {
    if (["Draft", "Cancelled"].includes(status)) continue;
    const indicator = settings.get_indicator({ docstatus: 1, status });
    assert.equal(indicator[0], status);
    assert.equal(indicator[2], `status,=,${status}`);
    // Native DocType states also give the form toolbar a meaningful indicator.
    const state = schema.states.find((state) => state.title === status);
    assert.ok(state, `Missing form indicator for ${status}`);
    assert.equal(state.color.toLowerCase(), indicator[1]);
  }
  assert.ok(settings.add_fields.includes("status"));
});

test("draft and cancelled lifecycle states take precedence over stale operational data", () => {
  assert.equal(
    settings.get_indicator({ docstatus: 0, status: "Resolved" })[0],
    "Draft"
  );
  assert.equal(
    settings.get_indicator({ docstatus: 2, status: "Partially Collected" })[0],
    "Cancelled"
  );
});
