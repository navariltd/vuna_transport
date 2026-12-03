const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
  const handlers = {};
  const context = {
    __: (value) => value,
    flt: Number,
    frappe: {
      ui: {
        form: {
          on: (kind, events) => {
            handlers[kind] = events;
          },
        },
      },
      db: {
        get_single_value: async () => "Returns",
        get_value: async () => ({
          message: {
            company: "Company",
            disabled: 0,
            is_group: 0,
            warehouse_type: "Stores",
          },
        }),
      },
      model: { can_create: () => true },
      msgprint: () => {},
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_request/return_request.js"
      ),
      "utf8"
    ),
    context
  );
  const buttons = new Map();
  const frm = {
    doc: {
      company: "Company",
      docstatus: 0,
      items: [],
      source_documents: [],
      return_context: "Depot",
    },
    perm: [{ write: 1 }],
    is_new: () => true,
    is_dirty: () => false,
    set_value: async (field, value) => {
      frm.doc[field] = value;
    },
    toggle_display() {},
    set_intro() {},
    add_custom_button: (label, action) => buttons.set(label, action),
    page: { set_inner_btn_group_as_primary() {} },
  };
  return { frm, context, handlers: handlers["Return Request"], buttons };
}

test("new requests use the configured same-company receiving warehouse", async () => {
  const state = fixture();
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Returns");
});

test("warehouse default preserves explicit choices and skips other companies", async () => {
  const state = fixture();
  state.frm.doc.return_warehouse = "Chosen";
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Chosen");
  state.frm.doc.return_warehouse = null;
  state.frm.doc.company = "Other";
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, null);
});

test("late default lookup cannot overwrite a user choice", async () => {
  const state = fixture();
  state.context.frappe.db.get_value = async () => {
    state.frm.doc.return_warehouse = "Chosen";
    return { message: { company: "Company" } };
  };
  await state.context.set_default_return_warehouse(state.frm);
  assert.equal(state.frm.doc.return_warehouse, "Chosen");
});

test("submitted manual depot returns expose Desk stock receipt and explain missing pickup method", () => {
  const state = fixture();
  state.frm.doc.docstatus = 1;
  state.frm.is_new = () => false;
  let message;
  state.context.frappe.msgprint = (value) => {
    message = value;
  };
  state.handlers.refresh(state.frm);
  assert.ok(state.buttons.has("Return Stock Entry"));
  assert.ok(state.buttons.has("Assign Pickup to Delivery Trip"));
  state.buttons.get("Assign Pickup to Delivery Trip")();
  assert.match(message, /Delivery Method arranged by Company/);
});
