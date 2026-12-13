const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function form({
  structure = "Old",
  isNew = false,
  write = true,
  canCreate = true,
  dirty = false,
} = {}) {
  const state = { properties: [], buttons: [], created: [], messages: [] };
  const frappe = {
    ui: {
      form: {
        on: (_doctype, handlers) => {
          state.handlers = handlers;
        },
      },
    },
    model: { can_create: () => canCreate },
    new_doc: (...args) => state.created.push(args),
    msgprint: (message) => state.messages.push(message),
  };
  vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, "../public/js/vehicle.js"), "utf8"),
    { frappe, __: (text) => text }
  );
  state.frm = {
    doc: {
      name: "VEH",
      company: "Company",
      vuna_transport_cost_structure: structure,
      vuna_disabled: 1,
    },
    perm: [{ write }],
    fields_dict: {},
    is_new: () => isNew,
    is_dirty: () => dirty,
    set_df_property: (...args) => state.properties.push(args),
    add_custom_button: (label, action, group) =>
      state.buttons.push({ label, action, group }),
  };
  state.handlers.refresh(state.frm);
  return state;
}

test("initial structure remains editable; an established structure is locked", () => {
  for (const options of [{ structure: null }, { isNew: true }, {}]) {
    const state = form(options);
    assert.equal(
      state.properties[0][2],
      options.structure === null || options.isNew ? 0 : 1
    );
  }
});

test("Change Cost Structure opens a new audit document under Actions", () => {
  const state = form();
  const button = state.buttons.find(
    (row) => row.label === "Change Cost Structure"
  );
  assert.equal(button.group, "Actions");
  button.action();
  assert.equal(state.created[0][0], "Vehicle Cost Structure Change");
  assert.equal(state.created[0][1].vehicle, "VEH");
  assert.equal(state.created[0][1].previous_cost_structure, "Old");
});

test("unsaved changes must be saved before preparing a costing change", () => {
  const state = form({ dirty: true });
  state.buttons.find((row) => row.label === "Change Cost Structure").action();
  assert.equal(state.created.length, 0);
  assert.match(state.messages[0], /Save the Vehicle/);
});

test("change action stays hidden without baseline or the necessary permissions", () => {
  for (const options of [
    { structure: null },
    { isNew: true },
    { write: false },
    { canCreate: false },
  ]) {
    assert.ok(
      !form(options).buttons.some(
        (row) => row.label === "Change Cost Structure"
      )
    );
  }
});
