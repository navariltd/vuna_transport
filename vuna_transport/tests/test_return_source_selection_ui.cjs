const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "../vuna_transport/doctype");
const definition = (kind) =>
  JSON.parse(fs.readFileSync(path.join(root, kind, kind + ".json"), "utf8"));

function fixture() {
  const handlers = {};
  const queries = {};
  const selected = { document_type: "Delivery Note" };
  const frappe = {
    ui: {
      form: {
        on(kind, events, handler) {
          handlers[kind] ||= {};
          if (typeof events === "string") handlers[kind][events] = handler;
          else Object.assign(handlers[kind], events);
        },
      },
    },
    get_doc: () => selected,
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(root, "return_request/return_request.js"),
      "utf8"
    ),
    { frappe, __: (value) => value }
  );
  const frm = {
    doc: {
      company: "Company",
      customer: "Customer",
      return_context: "Customer",
    },
    set_query: (name, ...args) => {
      queries[name] = args.at(-1);
    },
  };
  handlers["Return Request"].setup(frm);
  return { queries, frm, selected, handlers };
}

test("source type is a DocType Link and its document remains a Dynamic Link", () => {
  const fields = definition("return_request_source").fields;
  const type = fields.find((field) => field.fieldname === "document_type");
  const document = fields.find(
    (field) => field.fieldname === "source_document"
  );
  assert.equal(type.fieldtype, "Link");
  assert.equal(type.options, "DocType");
  assert.equal(document.fieldtype, "Dynamic Link");
  assert.equal(document.options, "document_type");
});

test("return reason picker offers enabled coded reasons", () => {
  const state = fixture();
  assert.equal(state.queries.return_reason().filters.disabled, 0);
});

test("customer and depot returns expose only their supported source types", () => {
  const state = fixture();
  assert.deepEqual(
    Array.from(state.queries.document_type(state.frm.doc).filters.name[1]),
    ["Delivery Note", "Sales Invoice"]
  );
  state.frm.doc.return_context = "Depot";
  assert.deepEqual(
    Array.from(state.queries.document_type(state.frm.doc).filters.name[1]),
    ["Stock Entry"]
  );
});

test("customer invoice sources allow submitted non-stock invoices for delivery-note resolution", () => {
  const state = fixture();
  state.selected.document_type = "Sales Invoice";
  const filters = state.queries.source_document(
    state.frm.doc,
    "Row",
    "ROW"
  ).filters;
  assert.equal(filters.customer, "Customer");
  assert.equal(filters.company, "Company");
  assert.equal(filters.docstatus, 1);
  assert.equal(filters.is_return, 0);
  assert.equal(filters.update_stock, undefined);
});

test("resolved invoice references stay visible as read-only links without replacing physical source rows", () => {
  const parent = definition("return_request");
  const reference = parent.fields.find(
    (field) => field.fieldname === "invoice_references"
  );
  assert.equal(reference.fieldtype, "Table MultiSelect");
  assert.equal(reference.read_only, 1);
  assert.equal(reference.options, "Return Request Invoice");
  const child = definition("return_request_invoice");
  assert.equal(child.istable, 1);
  assert.equal(child.fields[0].fieldtype, "Link");
  assert.equal(child.fields[0].options, "Sales Invoice");
});

test("a stale incompatible source type cannot browse documents", () => {
  const state = fixture();
  state.selected.document_type = "Stock Entry";
  assert.equal(
    state.queries.source_document(state.frm.doc, "Row", "ROW").filters.name[1],
    ""
  );
  state.frm.doc.return_context = "Depot";
  state.selected.document_type = "Delivery Note";
  assert.equal(
    state.queries.source_document(state.frm.doc, "Row", "ROW").filters.name[1],
    ""
  );
});

test("depot sources retain the receipt query and warehouse filter", () => {
  const state = fixture();
  state.frm.doc.return_context = "Depot";
  state.frm.doc.source_warehouse = "Depot";
  state.selected.document_type = "Stock Entry";
  const result = state.queries.source_document(state.frm.doc, "Row", "ROW");
  assert.ok(result.query.endsWith("get_return_source_query"));
  assert.equal(result.filters.warehouse, "Depot");
});

test("customer-only queries stay empty and silent in Depot mode or without a customer", () => {
  const state = fixture();
  for (const origin of ["Customer", "Depot"]) {
    state.frm.doc.return_context = origin;
    state.frm.doc.customer = null;
    for (const field of [
      "delivery_note",
      "sales_invoice",
      "proof_of_delivery",
      "credit_note",
      "refund_payment_entry",
    ]) {
      // The fixture has no popup or focus API: a side effect would throw here.
      assert.equal(state.queries[field]().filters.name[1], "");
    }
    const trip = state.queries.delivery_trip().filters;
    assert.equal(trip.company, "Company");
    assert.equal(trip.customer, undefined);
  }
});

test("return origin has a business label and collection details are mandatory without defaulting the method", () => {
  const fields = definition("return_request").fields;
  assert.equal(
    fields.find((field) => field.fieldname === "return_context").label,
    "Return From"
  );
  const method = fields.find((field) => field.fieldname === "delivery_method");
  assert.equal(method.reqd, 1);
  assert.equal(
    fields.find((field) => field.fieldname === "return_warehouse").reqd,
    1
  );
  assert.ok(!method.default);
  assert.ok(!method.mandatory_depends_on);
});

test("other selected Delivery Notes are excluded, but the current row stays selectable", () => {
  const state = fixture();
  state.selected.name = "CURRENT";
  state.selected.source_document = "DN-19";
  state.frm.doc.source_documents = [
    state.selected,
    { name: "OTHER", document_type: "Delivery Note", source_document: "DN-20" },
  ];
  const filters = state.queries.source_document(
    state.frm.doc,
    "Row",
    "CURRENT"
  ).filters;
  assert.equal(filters.name[0], "not in");
  assert.deepEqual(Array.from(filters.name[1]), ["DN-20"]);
  state.selected.name = "NEW";
  state.frm.doc.source_documents[0] = {
    name: "FIRST",
    document_type: "Delivery Note",
    source_document: "DN-19",
  };
  assert.deepEqual(
    Array.from(
      state.queries.source_document(state.frm.doc, "Row", "NEW").filters.name[1]
    ),
    ["DN-19", "DN-20"]
  );
});

test("exclusions are type-specific and update immediately when a source row is removed", () => {
  const state = fixture();
  state.selected.document_type = "Sales Invoice";
  state.frm.doc.source_documents = [
    {
      name: "DN",
      document_type: "Delivery Note",
      source_document: "SAME-NAME",
    },
    { name: "SI", document_type: "Sales Invoice", source_document: "SI-1" },
    { name: "BLANK", document_type: "Sales Invoice", source_document: null },
  ];
  let filters = state.queries.source_document(
    state.frm.doc,
    "Row",
    "NEW"
  ).filters;
  assert.deepEqual(Array.from(filters.name[1]), ["SI-1"]);
  assert.equal(filters.update_stock, undefined);
  state.frm.doc.source_documents.splice(1, 1);
  filters = state.queries.source_document(state.frm.doc, "Row", "NEW").filters;
  assert.equal(filters.name, undefined);
});

test("depot query receives only other selected Stock Entry names", () => {
  const state = fixture();
  state.frm.doc.return_context = "Depot";
  state.selected.document_type = "Stock Entry";
  state.frm.doc.source_documents = [
    { name: "CURRENT", document_type: "Stock Entry", source_document: "SE-1" },
    { name: "OTHER", document_type: "Stock Entry", source_document: "SE-2" },
  ];
  const query = state.queries.source_document(state.frm.doc, "Row", "CURRENT");
  assert.deepEqual(Array.from(query.filters.exclude_documents), ["SE-2"]);
});
