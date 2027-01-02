const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("planner uses Frappe's native filter count and clear buttons without replacing their markup", async () => {
  const control = () => ({
    classes: [],
    addClass(name) {
      this.classes.push(name);
      return this;
    },
    prop(name, value) {
      this[name] = value;
      return this;
    },
  });
  const filter_button = control();
  const filter_x_button = control();
  const selector = {};
  let options,
    initialized = 0,
    changed = 0;
  class FilterGroup {
    static make_buttons() {
      return { $selector: selector, filter_button, filter_x_button };
    }
    constructor(opts) {
      options = opts;
    }
    update_filter_button() {
      initialized++;
    }
  }
  const vuna_transport = { DispatchPlanning: {} };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/page/dispatch_planning/dispatch_planning.js"
      ),
      "utf8"
    ),
    {
      frappe: {
        provide() {},
        pages: { "dispatch-planning": {} },
        model: {
          with_doctype: async (doctype) =>
            assert.equal(doctype, "Transport Demand"),
        },
        ui: { FilterGroup },
      },
      vuna_transport,
      __: (text) => text,
    }
  );
  const c = Object.create(vuna_transport.DispatchPlanning.Controller.prototype);
  const host = {
    empty() {
      return this;
    },
    append(node) {
      assert.equal(node, selector);
      return this;
    },
  };
  Object.assign(c, {
    $root: { find: () => host },
    customer_context: { doctype: "Transport Demand" },
    filters_changed() {
      changed++;
    },
  });
  await c.make_native_filter_group();
  assert.equal(options.filter_button, filter_button);
  assert.equal(options.filter_x_button, filter_x_button);
  assert.equal(initialized, 1);
  assert.equal(filter_button.disabled, false);
  assert.ok(filter_button.classes.includes("btn-native-filter"));
  assert.ok(filter_x_button.classes.includes("btn-clear-native-filter"));
  options.on_change();
  assert.equal(changed, 1);
});

test("configured field picker stores metadata fieldnames without freezing labels", async () => {
  let handlers, choices;
  const properties = [];
  const frm = {
    doc: { field_key: "custom_branch", filter_label: "" },
    fields_dict: {
      field_key: {
        set_data: (data) => {
          choices = data;
        },
        refresh() {},
      },
    },
    set_df_property: (...args) => properties.push(args),
    trigger: (name) => handlers[name](frm),
  };
  const source = fs.readFileSync(
    path.join(
      __dirname,
      "../vuna_transport/doctype/dispatch_planning_filter/dispatch_planning_filter.js"
    ),
    "utf8"
  );
  vm.runInNewContext(source, {
    frappe: {
      ui: {
        form: {
          on: (_doctype, events) => {
            handlers = events;
          },
        },
      },
      call: async () => ({
        message: {
          doctype: "Transport Demand",
          fields: [
            {
              fieldname: "custom_branch",
              label: "Branch",
              fieldtype: "Link",
              options: "Branch",
            },
          ],
        },
      }),
    },
    __: (label, values) => label.replace("{0}", values?.[0]),
  });
  await handlers.refresh(frm);
  assert.equal(choices[0].value, "custom_branch");
  assert.equal(choices[0].label, "Branch");
  assert.equal(frm.doc.filter_label, "");
  assert.ok(
    properties.some(
      (args) =>
        args[0] === "filter_label" &&
        args[1] === "placeholder" &&
        args[2] === "Branch"
    )
  );
  frm.doc.filter_label = "Our branch";
  handlers.field_key(frm);
  assert.equal(frm.doc.filter_label, "Our branch");
});
