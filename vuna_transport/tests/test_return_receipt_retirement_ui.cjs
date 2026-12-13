const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

test("receipt decision controls are retired while legacy history remains read-only under Connections", () => {
  const root = path.join(__dirname, "../vuna_transport/doctype/return_request");
  const schema = JSON.parse(
    fs.readFileSync(path.join(root, "return_request.json"), "utf8")
  );
  const code = fs.readFileSync(path.join(root, "return_request.js"), "utf8");
  assert.equal(
    schema.fields.some((field) => field.fieldname === "review_receipt_outcome"),
    false
  );
  assert.doesNotMatch(code, /async (record|review)_receipt_outcome\(/);
  assert.doesNotMatch(
    code,
    /return_receipt_outcomes\.js|return_receipts\.(record|review)/
  );
  assert.ok(
    schema.field_order.indexOf("receipt_outcomes_section") >
      schema.field_order.indexOf("connections_tab")
  );
  assert.equal(
    schema.fields.find((field) => field.fieldname === "receipt_outcomes")
      .read_only,
    1
  );
  for (const name of ["refused_qty", "open_refused_qty"])
    assert.equal(
      schema.fields.find((field) => field.fieldname === name).hidden,
      1
    );
});
