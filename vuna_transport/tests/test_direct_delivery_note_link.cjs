const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = (name) =>
  fs.readFileSync(path.join(__dirname, "../public/js", name), "utf8");

function fixture(options) {
  const calls = [],
    messages = [],
    dialogs = [];
  let reloads = 0,
    dirty = false;
  const frm = {
    doc: { name: "DN" },
    is_dirty: () => dirty,
    reload_doc: async () => {
      reloads++;
    },
  };
  class Dialog {
    constructor(config) {
      this.config = config;
      this.values = {};
      this.fields_dict = Object.fromEntries(
        config.fields.map((df) => [df.fieldname, { df }])
      );
      this.button = {
        prop: (name, value) => {
          this.button[name] = value;
        },
      };
      dialogs.push(this);
    }
    get_value(key) {
      return this.values[key];
    }
    async set_value(key, value) {
      this.values[key] = value;
      this.fields_dict[key].df.onchange?.();
    }
    refresh_field() {}
    get_primary_btn() {
      return this.button;
    }
    show() {
      this.open = true;
    }
    hide() {
      this.open = false;
    }
  }
  const frappe = {
    provide() {},
    ui: { Dialog },
    utils: {
      escape_html: (value) =>
        value
          .replaceAll("&", "&amp;")
          .replaceAll("<", "&lt;")
          .replaceAll('"', "&quot;"),
      get_form_link: (_, name) =>
        "/app/delivery-note/" + encodeURIComponent(name),
    },
    call: async (request) => {
      calls.push(request);
      return {
        message: request.method.endsWith("get_link_options") ? options : "DN",
      };
    },
    msgprint: (message) => messages.push(message),
    show_alert() {},
  };
  const vuna_transport = { direct_delivery_note_link: {} };
  vm.runInNewContext(source("direct_delivery_note_link.js"), {
    frappe,
    vuna_transport,
    __: (text) => text,
  });
  return {
    frm,
    frappe,
    calls,
    messages,
    dialogs,
    show: () => vuna_transport.direct_delivery_note_link.show(frm),
    set_dirty: () => {
      dirty = true;
    },
    reloads: () => reloads,
  };
}

const load = (name) => ({
  name,
  rows: [
    {
      delivery_note_item: "DNI",
      load_item: name + "-ROW",
      item_code: "F01",
      quantity: 2,
    },
  ],
});

test("reviewing one load never saves until the user confirms the read-only matches", async () => {
  const f = fixture({
    loads: [load("TL")],
    existing_drafts: [],
    modified: "original",
  });
  await f.show();
  assert.equal(f.calls.length, 1);
  const dialog = f.dialogs[0];
  assert.equal(dialog.get_value("transport_load"), "TL");
  assert.equal(dialog.fields_dict.matches.df.read_only, 1);
  assert.equal(dialog.fields_dict.matches.df.cannot_add_rows, true);
  await dialog.config.primary_action();
  assert.equal(f.calls[1].type, "POST");
  assert.equal(f.calls[1].args.transport_load, "TL");
  assert.equal(f.calls[1].args.modified, "original");
  assert.equal(f.calls[1].args.mapping[0].load_item, "TL-ROW");
  assert.equal(dialog.open, false);
  assert.equal(f.reloads(), 1);
});

test("multiple loads require a choice and the visible matches follow that choice", async () => {
  const f = fixture({
    loads: [load("TL-A"), load("TL-B")],
    existing_drafts: [],
    modified: "original",
  });
  await f.show();
  const dialog = f.dialogs[0];
  assert.equal(dialog.button.disabled, true);
  assert.equal(dialog.fields_dict.matches.df.data.length, 0);
  await dialog.config.primary_action();
  assert.equal(f.calls.length, 1);
  await dialog.set_value("transport_load", "TL-B");
  assert.equal(dialog.fields_dict.matches.df.data[0].load_item, "TL-B-ROW");
  assert.equal(dialog.button.disabled, false);
});

test("existing allocation drafts are linked safely rather than duplicated", async () => {
  const f = fixture({
    loads: [],
    existing_drafts: ['DN-<img src="bad">'],
    modified: "original",
  });
  await f.show();
  assert.equal(f.dialogs.length, 0);
  assert.equal(f.calls.length, 1);
  assert.match(f.messages[0].message, /Existing delivery drafts/);
  assert.match(f.messages[0].message, /href="\/app\/delivery-note\//);
  assert.doesNotMatch(f.messages[0].message, /<img/);
});

test("dirty drafts cannot be reviewed or linked from an outdated preview", async () => {
  const f = fixture({
    loads: [load("TL")],
    existing_drafts: [],
    modified: "original",
  });
  f.set_dirty();
  await f.show();
  assert.equal(f.calls.length, 0);
  const current = fixture({
    loads: [load("TL")],
    existing_drafts: [],
    modified: "original",
  });
  await current.show();
  current.set_dirty();
  await current.dialogs[0].config.primary_action();
  assert.equal(current.calls.length, 1);
  assert.equal(current.reloads(), 0);
});

test("server rejection keeps the review open and permits a retry without reloading", async () => {
  const f = fixture({
    loads: [load("TL")],
    existing_drafts: [],
    modified: "original",
  });
  await f.show();
  f.frappe.call = async () => {
    throw Error("Quantity was already used");
  };
  await f.dialogs[0].config.primary_action();
  assert.equal(f.dialogs[0].open, true);
  assert.equal(f.dialogs[0].button.disabled, false);
  assert.equal(f.reloads(), 0);
});

test("the action is limited to saved writable unlinked Sales Order drafts", () => {
  const buttons = [];
  const context = {
    frappe: { ui: { form: { on() {} } }, model: { can_read: () => true } },
    __: (text) => text,
  };
  vm.runInNewContext(source("delivery_note.js"), context);
  const frm = {
    doc: { docstatus: 0, items: [{ against_sales_order: "SO" }] },
    perm: [{ write: 1 }],
    is_new: () => false,
    add_custom_button: (label) => buttons.push(label),
  };
  context.add_direct_load_link_action(frm);
  assert.deepEqual(buttons, ["Link Transport Load"]);
  for (const change of [
    { docstatus: 1 },
    { is_return: 1 },
    { vuna_delivery_load: "TL" },
    { vuna_shipment_diversion: "SD" },
    { items: [] },
  ]) {
    buttons.length = 0;
    context.add_direct_load_link_action({
      ...frm,
      doc: { ...frm.doc, ...change },
    });
    assert.equal(buttons.length, 0);
  }
  buttons.length = 0;
  context.add_direct_load_link_action({ ...frm, perm: [{ write: 0 }] });
  assert.equal(buttons.length, 0);
  context.add_direct_load_link_action({ ...frm, is_new: () => true });
  assert.equal(buttons.length, 0);
  context.frappe.model.can_read = () => false;
  context.add_direct_load_link_action(frm);
  assert.equal(buttons.length, 0);
});
