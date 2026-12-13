const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

function data(percentage = 70) {
  return {
    snapshot: {
      planning_status: "Fully Bundled",
      execution_status: "Partially Delivered",
      metrics: Object.fromEntries(
        ["bundled", "dispatched", "accepted"].map((key) => [
          key,
          {
            percentage: key === "accepted" ? percentage : 100,
            complete_lines: key === "accepted" ? 0 : 1,
            total_lines: 1,
          },
        ])
      ),
      rows: [
        {
          item_code: "MILK",
          item_name: "Milk",
          line_no: 1,
          uom: "Carton",
          conversion_factor: 24,
          required: 480,
          reserved: 24,
          bundled: 480,
          dispatched: 480,
          accepted: 336,
          rejected: 144,
          outstanding: 144,
        },
      ],
    },
    updated_on: "2026-12-13 12:00:00",
    movements: [
      { doctype: "Delivery Note", name: "DN-1", status: "Dispatched" },
    ],
  };
}

function setup() {
  const state = { requests: [], html: "", click: null };
  const vuna_transport = {};
  const frappe = {
    provide() {},
    utils: {
      escape_html: (value) =>
        String(value)
          .replaceAll("&", "&amp;")
          .replaceAll("<", "&lt;")
          .replaceAll(">", "&gt;")
          .replaceAll('"', "&quot;"),
      get_form_link: (kind, name) =>
        `/desk/${kind.toLowerCase().replaceAll(" ", "-")}/${encodeURIComponent(
          name
        )}`,
    },
    datetime: { str_to_user: (value) => value },
    call: async (request) => {
      state.requests.push(request);
      return { message: data() };
    },
    realtime: {
      on: (_event, handler) => {
        state.listener = handler;
      },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/transport_progress.js"),
      "utf8"
    ),
    {
      frappe,
      vuna_transport,
      __: (text, args = []) =>
        text.replace(/\{(\d+)\}/g, (_, index) => args[index]),
      format_number: (value, _format, precision) =>
        Number(value).toFixed(precision),
    }
  );
  state.actions = vuna_transport.transport_progress;
  state.frappe = frappe;
  state.frm = {
    doc: { name: "SO", docstatus: 1 },
    is_new: () => false,
    is_dirty: () => false,
    fields_dict: {
      vuna_transport_progress_html: {
        $wrapper: {
          html: (value) => {
            state.html = value;
          },
          text: (value) => {
            state.html = value;
          },
          find: () => ({
            on: (_event, handler) => {
              state.click = handler;
            },
          }),
        },
      },
    },
  };
  return state;
}

test("dashboard presents saved coverage and quantities in the Sales Order UOM", () => {
  const state = setup();
  const html = state.actions.render(data());
  assert.match(html, /70%/);
  assert.match(html, /14\.00/);
  assert.match(html, /6\.00/);
  assert.match(html, /1\.00 in drafts/);
  assert.match(html, /Carton/);
  assert.match(html, /average line coverage/);
  assert.match(html, /Rejected goods recorded on 1 item line/);
  assert.match(html, /\/desk\/delivery-note\/DN-1/);
});

test("all identifiers are escaped, including movement names and item descriptions", () => {
  const state = setup();
  const result = data();
  result.snapshot.rows[0].item_name = '<img src=x onerror="bad()">';
  result.movements[0].name = "<script>bad()</script>";
  const html = state.actions.render(result);
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes("<script>"));
  assert.ok(html.includes("&lt;img"));
  assert.ok(html.includes("&lt;script&gt;"));
});

test("refresh only reads the saved summary; it never sets source document fields", async () => {
  const state = setup();
  const original = JSON.stringify(state.frm.doc);
  await state.actions.refresh(state.frm);
  assert.equal(state.requests.length, 1);
  assert.match(state.requests[0].method, /get_sales_order_progress$/);
  assert.equal(JSON.stringify(state.frm.doc), original);
  await state.click();
  assert.equal(state.requests.length, 2);
});

test("draft, not-required and uninitialized states do not show misleading progress bars", () => {
  const state = setup();
  const result = data();
  result.snapshot.planning_status = "Draft";
  assert.match(state.actions.render(result), /Submit this Sales Order/);
  result.snapshot.planning_status = "Not Required";
  result.snapshot.rows = [];
  const empty = state.actions.render(result);
  assert.match(empty, /no items requiring transport/);
  assert.ok(!empty.includes('role="progressbar"'));
  assert.match(
    state.actions.render({ snapshot: null }),
    /not been initialized/
  );
  assert.match(
    state.actions.render({ snapshot: null, docstatus: 0 }),
    /Submit this Sales Order/
  );
  assert.match(
    state.actions.render({ snapshot: null, docstatus: 2 }),
    /cancelled/
  );
});

test("unsaved form edits prevent a request rather than showing old persisted progress as current", async () => {
  const state = setup();
  state.frm.is_dirty = () => true;
  await state.actions.refresh(state.frm);
  assert.equal(state.requests.length, 0);
  assert.match(state.html, /Save this Sales Order/);
});

test("late responses cannot replace a newer summary or a different Sales Order", async () => {
  const state = setup();
  const pending = [];
  state.frappe.call = () => new Promise((resolve) => pending.push(resolve));
  const old = state.actions.refresh(state.frm);
  const latest = state.actions.refresh(state.frm);
  pending[1]({ message: data(80) });
  await latest;
  pending[0]({ message: data(70) });
  await old;
  assert.match(state.html, /80%/);
  assert.ok(!state.html.includes("70%"));
});

test("server events refresh only the matching clean Sales Order", async () => {
  const state = setup();
  await state.actions.refresh(state.frm);
  state.listener({ sales_order: "OTHER" });
  assert.equal(state.requests.length, 1);
  await state.listener({ sales_order: "SO" });
  assert.equal(state.requests.length, 2);
});

test("failed reads show a retry hint instead of leaving an endless loading state", async () => {
  const state = setup();
  state.frappe.call = async () => {
    throw new Error("offline");
  };
  await state.actions.refresh(state.frm);
  assert.match(state.html, /Refresh the form to retry/);
  assert.ok(!state.html.includes("Loading"));
});

test("return metrics use four cards, source UOM and separate draft transfer reservations", () => {
  const state = setup();
  const result = data();
  result.snapshot.layout = {
    metrics: [
      ["accepted", "In Custody"],
      ["accepted", "Received"],
      ["accepted", "Inspected"],
      ["accepted", "Transferred"],
    ],
    columns: [
      ["required", "Requested"],
      ["transferred", "Transferred"],
    ],
    footnote: "<script>untrusted</script>",
  };
  Object.assign(result.snapshot.rows[0], {
    transferred: 48,
    transfer_reserved: 72,
  });
  const html = state.actions.render(result, "Return Request");
  assert.equal((html.match(/col-md-3/g) || []).length, 4);
  assert.match(html, /3.00 in drafts/);
  assert.match(html, /2.00/);
  assert.match(html, /source document UOM/);
  assert.ok(!html.includes("<script>"));
  assert.match(html, /&lt;script&gt;/);
});

test("other sources use the generic read API and ignore same-name events for another doctype", async () => {
  const state = setup();
  state.frm.doc.doctype = "Purchase Order";
  await state.actions.refresh(state.frm);
  assert.match(state.requests[0].method, /get_source_progress$/);
  assert.equal(state.requests[0].args.source_doctype, "Purchase Order");
  await state.listener({
    source_doctype: "Material Request",
    source_name: "SO",
  });
  assert.equal(state.requests.length, 1);
  await state.listener({ source_doctype: "Purchase Order", source_name: "SO" });
  assert.equal(state.requests.length, 2);
});

test("entirely diverted goods do not show an unfulfillable inspection progress bar", () => {
  const state = setup();
  const html = state.actions.metric("Inspected", { not_applicable: true }, 3);
  assert.match(html, /Handled by diversion/);
  assert.ok(!html.includes('role="progressbar"'));
});
