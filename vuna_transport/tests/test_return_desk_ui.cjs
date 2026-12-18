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
        get_value: async (doctype) => ({
          message: {
            ...(doctype === "Company"
              ? { vuna_default_return_warehouse: "Returns" }
              : {}),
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
  const buttonGroups = new Map();
  const groups = [];
  const primaryGroups = new Set();
  const visibility = new Map();
  const required = new Map();
  const properties = new Map();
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
      const values = typeof field === "string" ? { [field]: value } : field;
      for (const [name, next] of Object.entries(values)) {
        await Promise.resolve();
        if (frm.doc[name] === next) continue;
        frm.doc[name] = next;
        await handlers["Return Request"][name]?.(frm);
      }
    },
    clear_table: (field) => {
      frm.doc[field] = [];
    },
    refresh_fields() {},
    refresh() {},
    toggle_display: (field, visible) => visibility.set(field, visible),
    toggle_reqd: (field, value) => required.set(field, value),
    set_df_property: (field, property, value) =>
      properties.set(`${field}.${property}`, value),
    set_intro() {},
    add_custom_button: (label, action, group) => {
      buttons.set(label, action);
      buttonGroups.set(label, group);
      if (group && !groups.includes(group)) groups.push(group);
    },
    remove_custom_button: (label) => buttons.delete(label),
    page: {
      set_inner_btn_group_as_primary: (group) => primaryGroups.add(group),
      get_inner_group_button: (group) => ({
        label: group,
        length: groups.includes(group) ? 1 : 0,
        insertAfter(other) {
          groups.splice(groups.indexOf(group), 1);
          groups.splice(groups.indexOf(other.label) + 1, 0, group);
        },
      }),
    },
  };
  return {
    frm,
    context,
    allHandlers: handlers,
    handlers: handlers["Return Request"],
    buttons,
    buttonGroups,
    groups,
    primaryGroups,
    visibility,
    required,
    properties,
  };
}

test("Sales Return stays in the primary Create menu after Actions without receipt recording", () => {
  for (const multi of [false, true]) {
    const f = fixture();
    Object.assign(f.frm.doc, {
      docstatus: 1,
      return_context: "Customer",
      status: "Awaiting Receipt",
      process_version: "Custody and Inspection",
      transport_arranged_by: "Company",
      proof_of_delivery: "POD-1",
      delivery_note: "DN-1",
      items: [{ item_code: "MILK" }],
      source_documents: multi ? [{}, {}] : [{}],
      __onload: {
        return_actions: {
          actions: {
            receive: { allowed: true },
            pickup: { allowed: true },
            record: { allowed: true },
          },
          document_workflow: true,
          notices: [],
        },
      },
    });
    f.frm.is_new = () => false;
    let triggered;
    f.frm.trigger = (name) => {
      triggered = name;
    };
    f.handlers.refresh(f.frm);
    assert.equal(f.buttonGroups.get("Sales Return"), "Create");
    assert.equal(f.buttons.has("Record Receipt Outcomes"), false);
    assert.ok(f.primaryGroups.has("Create"));
    assert.deepEqual(f.groups, ["Actions", "Create"]);
    f.buttons.get("Sales Return")();
    assert.equal(triggered, "create_return_documents");
  }
});

test("Goods Location is an inline mandatory choice only for an editable POD-linked customer return", () => {
  const f = fixture();
  f.handlers.refresh(f.frm);
  assert.equal(f.visibility.get("custody"), false);
  Object.assign(f.frm.doc, {
    return_context: "Customer",
    proof_of_delivery: "POD",
  });
  f.handlers.refresh(f.frm);
  assert.equal(f.visibility.get("custody"), true);
  assert.equal(f.required.get("custody"), true);
  assert.equal(f.properties.get("custody.read_only"), false);
  f.frm.doc.__onload = { goods_location_editable: false };
  f.handlers.refresh(f.frm);
  assert.equal(f.required.get("custody"), false);
  assert.equal(f.properties.get("custody.read_only"), true);
  f.frm.doc.return_context = "Depot";
  f.handlers.refresh(f.frm);
  assert.equal(f.properties.get("custody.read_only"), true);
});

test("receipt recording is unavailable for draft, depot, closed, diversion and read-only requests", () => {
  for (const changes of [
    { docstatus: 0 },
    { return_context: "Depot" },
    { status: "Closed" },
    { status: "Cancelled" },
    { shipment_diversion: "SD-1" },
    { readonly: true },
  ]) {
    const f = fixture();
    Object.assign(
      f.frm.doc,
      {
        docstatus: 1,
        return_context: "Customer",
        status: "Awaiting Receipt",
        items: [{ item_code: "MILK" }],
        source_documents: [{}, {}],
      },
      changes
    );
    if (changes.readonly) f.frm.perm = [{ write: 0 }];
    f.handlers.refresh(f.frm);
    assert.equal(f.buttons.has("Record Receipt Outcomes"), false);
  }
});

test("receipt recording stays retired for ordinary and diverted returns", () => {
  for (const diverted of [true, false]) {
    const f = fixture();
    Object.assign(f.frm.doc, {
      name: "RR-2026-00016",
      docstatus: 1,
      return_context: "Customer",
      status: "Awaiting Inspection",
      shipment_diversion: null,
      source_documents: [{}, {}],
      items: [{ item_code: "MILK" }],
      __onload: { has_receipt_diversion: diverted },
    });
    f.handlers.refresh(f.frm);
    assert.equal(f.buttons.has("Record Receipt Outcomes"), false);
  }
});

test("existing work suppresses duplicate creation without adding reference-only toolbar actions", () => {
  const f = fixture();
  Object.assign(f.frm.doc, {
    docstatus: 1,
    return_context: "Customer",
    status: "Awaiting Receipt",
    source_documents: [{}, {}],
    items: [{ item_code: "MILK" }],
    __onload: {
      return_actions: {
        actions: {
          record: { allowed: false },
          receive: { allowed: false },
          inspect: { allowed: false },
          pickup: { allowed: false },
        },
        existing: {
          return_drafts: [{ doctype: "Delivery Note", name: "RETURN-1" }],
          returns: [{ doctype: "Delivery Note", name: "RETURN-2" }],
          inspections: [{ doctype: "Return Inspection", name: "RI-1" }],
          pickups: [{ doctype: "Transport Trip Task", name: "TASK-1" }],
          demands: [{ doctype: "Transport Demand", name: "TD-1" }],
          diversions: [{ doctype: "Shipment Diversion", name: "SD-1" }],
        },
        document_workflow: true,
        notices: [],
      },
    },
  });
  f.handlers.refresh(f.frm);
  assert.equal(f.buttons.has("Record Receipt Outcomes"), false);
  assert.equal(f.buttons.has("Assign Pickup to Delivery Trip"), false);
  assert.equal(f.buttons.has("Sales Return"), false);
  assert.equal(
    [...f.buttons.keys()].some((label) => label.startsWith("Open ")),
    false
  );
  assert.equal(f.visibility.get("create_return_documents"), false);
});

test("eligible new work stays available beside existing receipts without posting anything", () => {
  const f = fixture();
  Object.assign(f.frm.doc, {
    docstatus: 1,
    return_context: "Customer",
    status: "Awaiting Receipt",
    items: [{ item_code: "MILK" }],
    source_documents: [{}, {}],
    __onload: {
      return_actions: {
        actions: {
          record: { allowed: true },
          receive: { allowed: true },
          inspect: { allowed: true },
        },
        existing: { returns: [{ doctype: "Delivery Note", name: "RETURN-1" }] },
        document_workflow: true,
        notices: [],
      },
    },
  });
  let action;
  f.frm.trigger = (value) => {
    action = value;
  };
  f.handlers.refresh(f.frm);
  assert.ok(f.buttons.has("Sales Return"));
  assert.ok(f.buttons.has("Return Inspection"));
  assert.equal(f.buttons.has("Open Sales Return"), false);
  f.buttons.get("Sales Return")();
  assert.equal(action, "create_return_documents");
  assert.equal(f.visibility.get("create_return_inspections"), true);
});

test("setup explanations are escaped and unavailable actions remain hidden", () => {
  const f = fixture();
  Object.assign(f.frm.doc, {
    docstatus: 1,
    return_context: "Customer",
    status: "Awaiting Receipt",
    items: [{ item_code: "MILK" }],
    source_documents: [{}, {}],
    __onload: {
      return_actions: {
        actions: {},
        existing: {},
        document_workflow: true,
        notices: ["Choose <warehouse>"],
      },
    },
  });
  f.context.frappe.utils = {
    escape_html: (text) => text.replaceAll("<", "&lt;").replaceAll(">", "&gt;"),
  };
  let intro;
  f.frm.set_intro = (text) => {
    intro = text;
  };
  f.handlers.refresh(f.frm);
  assert.equal(intro, "Choose &lt;warehouse&gt;");
  assert.equal(f.buttons.has("Record Receipt Outcomes"), false);
});

function collectionFixture(tasks, allowed = true) {
  const f = fixture();
  const mapped = [],
    dialogs = [],
    messages = [];
  Object.assign(f.frm.doc, {
    name: "RR-1",
    docstatus: 1,
    status: "Awaiting Pickup",
    return_context: "Customer",
    source_documents: [{}, {}],
    items: [{ item_code: "MILK" }],
    __onload: {
      return_actions: {
        actions: { collect: { allowed } },
        collection_tasks: tasks,
        document_workflow: true,
        notices: [],
      },
    },
  });
  f.context.frappe.model.open_mapped_doc = (options) => mapped.push(options);
  f.context.frappe.msgprint = (message) => messages.push(message);
  f.context.frappe.ui.Dialog = class {
    constructor(options) {
      this.options = options;
      dialogs.push(this);
    }
    show() {
      this.shown = true;
    }
    hide() {
      this.hidden = true;
    }
  };
  f.handlers.refresh(f.frm);
  return { ...f, mapped, dialogs, messages };
}
const pickupTask = (name, sequence = 1) => ({
  name,
  sequence,
  delivery_trip: "TRIP-1",
  delivery_stop: `STOP-${sequence}`,
  address: `Address ${sequence}`,
});

test("one eligible pickup opens the existing mapped proof workflow directly from Create", () => {
  const f = collectionFixture([pickupTask("TASK-1")]);
  assert.equal(f.buttonGroups.get("Proof of Collection"), "Create");
  f.buttons.get("Proof of Collection")();
  assert.equal(f.dialogs.length, 0);
  assert.equal(f.mapped.length, 1);
  assert.equal(
    f.mapped[0].method,
    "vuna_transport.services.execution.transfer_proof_service.make_transfer_proof"
  );
  assert.equal(f.mapped[0].source_name, "TASK-1");
  assert.equal(
    f.mapped[0].frm,
    undefined,
    "Return Request must not replace the pickup task as mapper source"
  );
});

test("multiple pickups require a choice and never send a task outside the offered assignments", () => {
  const f = collectionFixture([pickupTask("TASK-1"), pickupTask("TASK-2", 2)]);
  f.buttons.get("Proof of Collection")();
  assert.equal(f.mapped.length, 0);
  const dialog = f.dialogs[0];
  assert.ok(dialog.shown);
  assert.equal(dialog.options.fields[0].reqd, 1);
  assert.deepEqual(
    Array.from(dialog.options.fields[0].options, (row) => row.value),
    ["TASK-1", "TASK-2"]
  );
  dialog.options.primary_action({ pickup_task: "OTHER-TASK" });
  assert.equal(f.mapped.length, 0);
  assert.equal(dialog.hidden, undefined);
  dialog.options.primary_action({ pickup_task: "TASK-2" });
  assert.equal(f.mapped[0].source_name, "TASK-2");
  assert.ok(dialog.hidden);
});

test("proof convenience action stays hidden without eligible work or server permission", () => {
  for (const [tasks, allowed] of [
    [[], true],
    [[pickupTask("TASK-1")], false],
  ]) {
    const f = collectionFixture(tasks, allowed);
    assert.equal(f.buttons.has("Proof of Collection"), false);
    assert.equal(f.mapped.length, 0);
  }
});

test("unsaved Return Request changes block mapping, including changes while the picker is open", () => {
  const f = collectionFixture([pickupTask("TASK-1"), pickupTask("TASK-2", 2)]);
  f.frm.is_dirty = () => true;
  f.buttons.get("Proof of Collection")();
  assert.equal(f.dialogs.length, 0);
  assert.equal(f.mapped.length, 0);
  f.frm.is_dirty = () => false;
  f.buttons.get("Proof of Collection")();
  f.frm.is_dirty = () => true;
  f.dialogs[0].options.primary_action({ pickup_task: "TASK-1" });
  assert.equal(f.mapped.length, 0);
  assert.ok(f.messages.includes("Save your changes first."));
});

test("switching either return origin clears source state before refresh and preserves shared details", async () => {
  for (const origin of ["Customer", "Depot"]) {
    const { frm, handlers } = fixture();
    const staleFields = [
      "delivery_note",
      "sales_invoice",
      "source_stock_entry",
      "sales_order",
      "delivery_order",
      "delivery_trip",
      "transport_demand",
      "delivery_address",
      "pickup_address",
      "rejecting_warehouse",
      "custody",
      "responsible_party",
      "physical_resolution",
      "commercial_resolution",
      "return_stock_document",
      "credit_note",
      "replacement_sales_order",
      "refund_payment_entry",
      "replacement_delivery_reference",
      "resolved_by",
      "resolved_on",
      "return_remarks",
      "no_further_action_remarks",
      "customer",
      "source_warehouse",
      "delivery_method",
      "transport_arranged_by",
    ];
    for (const field of staleFields) frm.doc[field] = "STALE";
    for (const table of [
      "items",
      "source_documents",
      "invoice_references",
      "return_documents",
      "return_reasons",
      "custody_events",
    ])
      frm.doc[table] = [{ name: "STALE" }];
    for (const field of [
      "expected_return_qty",
      "returned_qty",
      "diverted_qty",
      "return_difference_qty",
    ])
      frm.doc[field] = 12;
    frm.doc.return_context = origin;
    frm.doc.return_source = "Customer Return";
    frm.doc.status = "Awaiting Receipt";
    frm.doc.no_further_action = 1;
    frm.doc.return_warehouse = "Chosen Returns";
    frm.doc.notes = "Keep general notes";
    handlers.onload(frm);
    let refreshed = false;
    frm.refresh = () => {
      for (const field of staleFields)
        assert.equal(frm.doc[field], null, field);
      for (const table of [
        "items",
        "source_documents",
        "invoice_references",
        "return_documents",
        "return_reasons",
        "custody_events",
      ])
        assert.equal(frm.doc[table].length, 0, table);
      for (const field of [
        "expected_return_qty",
        "returned_qty",
        "diverted_qty",
        "return_difference_qty",
        "no_further_action",
      ])
        assert.equal(frm.doc[field], 0, field);
      assert.equal(frm.doc.return_source, "Manual");
      assert.equal(frm.doc.status, "Draft");
      assert.equal(frm.doc.company, "Company");
      assert.equal(frm.doc.return_warehouse, "Chosen Returns");
      assert.equal(frm.doc.notes, "Keep general notes");
      assert.equal(frm._resetting_return_context, false);
      refreshed = true;
    };
    await handlers.return_context(frm);
    assert.equal(refreshed, true);
    assert.equal(frm._return_request_customer, null);
  }
});

test("origin reset leaves submitted, proof-linked and diversion-linked requests untouched", async () => {
  for (const guard of [
    { docstatus: 1 },
    { proof_of_delivery: "POD" },
    { shipment_diversion: "SD" },
  ]) {
    const { frm, handlers } = fixture();
    Object.assign(frm.doc, guard, {
      items: [{ name: "ITEM" }],
      delivery_note: "DN",
    });
    const original = JSON.stringify(frm.doc);
    await handlers.return_context(frm);
    assert.equal(JSON.stringify(frm.doc), original);
  }
});

test("source-table returns hide duplicate header sources while older requests retain their links", () => {
  const definition = JSON.parse(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/doctype/return_request/return_request.json"
      ),
      "utf8"
    )
  );
  const state = fixture();
  for (const [fieldname, context] of [
    ["delivery_note", "Customer"],
    ["sales_invoice", "Customer"],
    ["source_stock_entry", "Depot"],
  ]) {
    const field = definition.fields.find(
      (field) => field.fieldname === fieldname
    );
    state.frm.doc.return_context = context;
    state.frm.doc[fieldname] = "ORIGINAL";
    const visible = () =>
      vm.runInNewContext(field.depends_on.slice(5), { doc: state.frm.doc });
    for (const count of [1, 2]) {
      state.frm.doc.source_documents = Array.from(
        { length: count },
        () => ({})
      );
      state.handlers.refresh(state.frm);
      assert.equal(
        visible(),
        false,
        `${fieldname} duplicates the source table`
      );
      assert.notEqual(
        state.visibility.get(fieldname),
        true,
        "refresh must not unhide duplicates"
      );
    }
    state.frm.doc.source_documents = [];
    assert.equal(
      visible(),
      true,
      "legacy source remains accessible without table rows"
    );
    state.frm.doc[fieldname] = null;
    assert.equal(
      visible(),
      false,
      "empty legacy fields should not occupy the form"
    );
  }
  const order = definition.field_order;
  assert.ok(order.indexOf("source_documents") < order.indexOf("items"));
  assert.ok(order.indexOf("source_section") > order.indexOf("connections_tab"));
  assert.ok(order.indexOf("delivery_trip") > order.indexOf("connections_tab"));
});

test("Get Items stays visible on manual drafts as source rows are added or completed", () => {
  const state = fixture();
  const sources = {
    cannot_add_rows: true,
    cannot_delete_rows: true,
    refresh() {},
  };
  const items = { refresh() {} };
  const properties = {};
  state.frm.fields_dict = {
    source_documents: { grid: sources },
    items: { grid: items },
  };
  state.frm.set_df_property = (field, property, value) => {
    properties[field + "." + property] = value;
  };
  for (const rows of [
    [],
    [{}],
    [{ document_type: "Stock Entry", source_document: "STE" }],
  ]) {
    state.frm.doc.source_documents = rows;
    state.handlers.refresh(state.frm);
    assert.equal(state.visibility.get("get_items"), true);
    assert.equal(properties["source_documents.read_only"], false);
    assert.equal(sources.cannot_add_rows, false);
    assert.equal(sources.cannot_delete_rows, false);
    assert.equal(items.cannot_add_rows, true);
  }
  state.allHandlers["Return Request Source"].source_documents_remove(state.frm);
  assert.equal(state.visibility.get("get_items"), true);
});

test("proof-linked and submitted sources stay locked, and opening a manual draft restores source editing", () => {
  const state = fixture();
  const sources = { refresh() {} };
  state.frm.fields_dict = { source_documents: { grid: sources } };
  for (const change of [
    { docstatus: 1 },
    { docstatus: 0, proof_of_delivery: "POD" },
    { proof_of_delivery: null, shipment_diversion: "SD" },
  ]) {
    Object.assign(state.frm.doc, change);
    state.context.update_return_entry_controls(state.frm);
    assert.equal(state.visibility.get("get_items"), false);
    assert.equal(sources.cannot_add_rows, true);
  }
  Object.assign(state.frm.doc, {
    docstatus: 0,
    proof_of_delivery: null,
    shipment_diversion: null,
  });
  state.context.update_return_entry_controls(state.frm);
  assert.equal(state.visibility.get("get_items"), true);
  assert.equal(sources.cannot_add_rows, false);
});

test("Get Items explains incomplete source selection without a server request", async () => {
  const state = fixture();
  let calls = 0;
  const messages = [];
  state.frm.call = async () => {
    calls++;
  };
  state.context.frappe.msgprint = (message) => messages.push(message);
  await state.handlers.get_items(state.frm);
  assert.match(messages.at(-1), /pickup depot/);
  state.frm.doc.source_warehouse = "Depot";
  state.frm.doc.source_documents = [{ document_type: "Stock Entry" }];
  await state.handlers.get_items(state.frm);
  assert.match(messages.at(-1), /source document in each source row/);
  assert.equal(calls, 0);
});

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
  assert.match(message, /company-arranged Delivery Method/);
});
