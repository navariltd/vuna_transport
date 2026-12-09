const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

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
