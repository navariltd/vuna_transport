const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

test("manual handover selectors independently filter vehicles by source and target warehouse", () => {
  let handlers;
  const queries = {};
  const rows = {
    Detail: { ROW: { s_warehouse: "SHARED-A", t_warehouse: "SHARED-B" } },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(__dirname, "../public/js/return_pickup_stock_entry.js"),
      "utf8"
    ),
    {
      frappe: {
        ui: {
          form: {
            on: (_kind, events) => {
              handlers = events;
            },
          },
        },
      },
      locals: rows,
    }
  );
  handlers.setup({
    doc: { company: "Company" },
    fields_dict: { items: { grid: { get_field: () => ({}) } } },
    set_query: (name, table, query) => {
      assert.equal(table, "items");
      queries[name] = query;
    },
  });
  assert.equal(
    queries.vuna_stock_vehicle({}, "Detail", "ROW").filters.warehouse,
    "SHARED-A"
  );
  assert.equal(
    queries.to_vuna_stock_vehicle({}, "Detail", "ROW").filters.warehouse,
    "SHARED-B"
  );
  assert.equal(
    queries.vuna_stock_vehicle({}, "Detail", "ROW").query,
    "vuna_transport.services.execution.vehicle_inventory_service.get_warehouse_vehicles"
  );
  rows.Detail.ROW.t_warehouse = "SHARED-A";
  assert.equal(
    queries.to_vuna_stock_vehicle({}, "Detail", "ROW").filters.warehouse,
    "SHARED-A"
  );
});
