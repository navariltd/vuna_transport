const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("bounded layout follows page visibility rather than URL spelling and is removed on exit", () => {
  const classes = new Set();
  const handlers = new Map();
  const chain = {
    on(name, callback) {
      handlers.set(name, callback);
      return this;
    },
    addClass() {
      return this;
    },
    closest() {
      return this;
    },
    find() {
      return this;
    },
    remove() {
      return this;
    },
    empty() {
      return this;
    },
  };
  const frappe = {
    provide() {},
    pages: { "dispatch-planning": {} },
    ui: { make_app_page() {} },
    require: () => new Promise(() => {}),
    dispatch_planning_controller: { open_from_route() {} },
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
      vuna_transport: { DispatchPlanning: {} },
      $: () => chain,
      __: (text) => text,
      document: {
        body: {
          classList: {
            add: (name) => classes.add(name),
            remove: (name) => classes.delete(name),
          },
        },
      },
    }
  );
  const page = frappe.pages["dispatch-planning"];
  const wrapper = { page: { set_secondary_action() {} } };
  page.on_page_load(wrapper);
  for (let visit = 0; visit < 2; visit++) {
    page.on_page_show(wrapper);
    assert.ok(classes.has("dispatch-planning-active"));
    handlers.get("hide.dp-workspace")();
    assert.equal(classes.has("dispatch-planning-active"), false);
  }
});
