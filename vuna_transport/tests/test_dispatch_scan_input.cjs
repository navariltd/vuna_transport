const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const flush = () => new Promise((resolve) => setImmediate(resolve));

// Frappe's jQuery request supports then/catch, but not native finally.
function request(promise) {
  return {
    then(yes, no) {
      return request(promise.then(yes, no));
    },
    catch(no) {
      return request(promise.catch(no));
    },
  };
}

async function screen(actions = { Dispatched: true }) {
  const elements = new Map();
  let visible = true;
  const document = { hidden: false, activeElement: null };
  const listeners = new Map();
  const window = {
    addEventListener(name, handler) {
      if (!listeners.has(name)) listeners.set(name, new Set());
      listeners.get(name).add(handler);
    },
    removeEventListener(name, handler) {
      listeners.get(name)?.delete(handler);
    },
  };
  function element(selector) {
    if (!elements.has(selector)) {
      const state = {
        handlers: {},
        properties: { disabled: false },
        value: "",
        markup: "",
        focuses: 0,
        length: 0,
        is() {
          return visible;
        },
        find: element,
        text(value) {
          this.markup = value;
          return this;
        },
        attr(name, value) {
          this.properties[name] = value;
          return this;
        },
        html(value) {
          this.markup = value;
          return this;
        },
        val(value) {
          if (value === undefined) return this.value;
          this.value = value;
          return this;
        },
        prop(key, value) {
          this.properties[key] = value;
          return this;
        },
        on(event, handler) {
          this.handlers[event] = handler;
          return this;
        },
        trigger(event) {
          if (event === "focus") this.focuses++;
          return this;
        },
        data() {
          return "Dispatched";
        },
        removeClass() {
          return this;
        },
        addClass() {
          return this;
        },
      };
      elements.set(selector, state);
    }
    return elements.get(selector);
  }
  const calls = [];
  const dialogs = [];
  let resolve, reject, camera;
  const frappe = {
    pages: { "dispatch-scan": {} },
    ui: {
      make_app_page: () => ({ set_secondary_action() {} }),
      Scanner: function (options) {
        camera = options;
        this.scan = () => {};
      },
    },
    utils: {
      escape_html: (value) =>
        String(value)
          .replaceAll("&", "&amp;")
          .replaceAll("<", "&lt;")
          .replaceAll(">", "&gt;"),
    },
    call(options) {
      if (options.method.endsWith("get_available_scan_actions"))
        return Promise.resolve({ message: actions });
      calls.push(options);
      return request(
        new Promise((yes, no) => {
          resolve = yes;
          reject = (error) => {
            if (error?.responseJSON?._server_messages && !options.silent)
              dialogs.push(error);
            no(error);
          };
        })
      );
    },
  };
  vm.runInNewContext(
    fs.readFileSync(
      path.join(
        __dirname,
        "../vuna_transport/page/dispatch_scan/dispatch_scan.js"
      ),
      "utf8"
    ),
    {
      frappe,
      window,
      document,
      $: element,
      __: (text, args = []) => text.replace(/\{(\d+)\}/g, (_, i) => args[i]),
    }
  );
  frappe.pages["dispatch-scan"].on_page_load("wrapper");
  await flush();
  return {
    element,
    calls,
    dialogs,
    document,
    listeners,
    visibility(value) {
      visible = value;
    },
    emit(name, event) {
      for (const handler of listeners.get(name) || []) handler(event);
    },
    complete: (result = { delivery_note: "DN-1", status: "Dispatched" }) =>
      resolve({ message: result }),
    fail: (error = new Error("Denied")) => reject(error),
    camera: () => camera,
  };
}

test("manual Enter submits trimmed tokens and queues scans until the previous request finishes", async () => {
  const state = await screen();
  const input = state.element(".scanner-input");
  input.val("  VUNA-DN-1:DN-1:signature\r\n");
  let prevented = false;
  input.handlers.keydown({
    key: "Enter",
    preventDefault() {
      prevented = true;
    },
  });
  await flush();
  assert.ok(prevented);
  assert.equal(state.calls[0].args.token, "VUNA-DN-1:DN-1:signature");
  assert.equal(state.calls[0].args.action, "Dispatched");
  assert.equal(input.value, "");
  assert.equal(input.properties.disabled, false);
  input.val("SECOND");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  await flush();
  assert.equal(state.calls.length, 1);
  state.complete();
  await flush();
  assert.equal(state.calls.length, 2);
  assert.equal(state.calls[1].args.token, "SECOND");
  state.complete();
  await flush();
  assert.equal(input.properties.disabled, false);
  assert.equal(input.focuses, 1);
  assert.match(state.element(".scan-result").markup, /DN-1/);
  input.val("NEXT-TOKEN");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  await flush();
  assert.equal(state.calls.length, 3);
  assert.equal(state.calls[2].args.token, "NEXT-TOKEN");
  state.complete();
  await flush();
  assert.equal(input.properties.disabled, false);
});

test("empty input does nothing and failures leave hardware input ready to retry", async () => {
  const state = await screen();
  const input = state.element(".scanner-input");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  await flush();
  assert.equal(state.calls.length, 0);
  input.val("INVALID");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  await flush();
  state.fail();
  await flush();
  assert.equal(input.properties.disabled, false);
  assert.equal(input.focuses, 1);
  assert.match(
    state.element(".scan-result").markup,
    /Scan could not be applied/
  );
});

test("camera uses the same authenticated scan path", async () => {
  const state = await screen();
  state.element(".start-scan").handlers.click();
  state.camera().on_scan({ decodedText: "CAMERA-TOKEN" });
  await flush();
  assert.equal(state.calls[0].args.token, "CAMERA-TOKEN");
  state.complete();
  await flush();
});

test("duplicate scans show the server reason inline without a dialog and allow the next queued scan", async () => {
  const state = await screen();
  sendScan(state, "DUPLICATE");
  sendScan(state, "NEXT-NOTE");
  await flush();
  assert.equal(state.calls[0].silent, true);
  const message =
    "Delivery Note MAT-DN-2026-00076 is Loaded; it cannot be marked loaded.";
  state.fail({
    responseJSON: {
      _server_messages: JSON.stringify([JSON.stringify({ message })]),
    },
  });
  await flush();
  assert.equal(state.dialogs.length, 0);
  // The queued scan starts without the user dismissing anything.
  assert.equal(state.calls.length, 2);
  state.complete();
  await flush();
  sendScan(state, "DUPLICATE-AGAIN");
  await flush();
  state.fail({
    responseJSON: {
      _server_messages: JSON.stringify([JSON.stringify({ message })]),
    },
  });
  await flush();
  assert.match(
    state.element(".scan-result").markup,
    /MAT-DN-2026-00076 is Loaded/
  );
  assert.equal(state.element(".scanner-input").properties.disabled, false);
  assert.equal(state.dialogs.length, 0);
});

test("inline validation escapes server content and malformed errors use the fallback", async () => {
  const state = await screen();
  sendScan(state, "INVALID");
  await flush();
  state.fail({
    responseJSON: {
      _server_messages: JSON.stringify([
        { message: "Invalid <img src=x onerror=alert(1)>" },
      ]),
    },
  });
  await flush();
  assert.match(state.element(".scan-result").markup, /&lt;img/);
  assert.ok(!state.element(".scan-result").markup.includes("<img"));
  sendScan(state, "ANOTHER");
  await flush();
  state.fail({
    responseJSON: {
      _server_messages: "not json",
      exception: "private traceback",
    },
  });
  await flush();
  assert.match(
    state.element(".scan-result").markup,
    /Scan could not be applied/
  );
  assert.ok(
    !state.element(".scan-result").markup.includes("private traceback")
  );
});

test("users without scan actions do not get a hardware input", async () => {
  const state = await screen({});
  assert.match(
    state.element(".layout-main-section").markup,
    /do not have permission/
  );
  assert.equal(state.element(".scanner-input").handlers.keydown, undefined);
  assert.equal(state.listeners.size, 0);
});

test("readiness and bounded history retain previous results while processing the next note", async () => {
  const state = await screen();
  assert.match(state.element(".scan-readiness").markup, /Ready to scan/);
  for (let i = 1; i <= 22; i++) {
    sendScan(state, "VUNA-DN-1:DN-" + i + ":signature");
    await flush();
    assert.match(
      state.element(".scan-readiness").markup,
      /1 awaiting confirmation/
    );
    if (i > 1)
      assert.match(
        state.element(".scan-result").markup,
        new RegExp("DN-" + (i - 1))
      );
    state.complete({
      delivery_note: "DN-" + i,
      customer_name: "Customer <unsafe>",
      status: "Dispatched",
    });
    await flush();
  }
  assert.match(state.element(".scan-readiness").markup, /Ready to scan/);
  const history = state.element(".scan-history").markup;
  assert.equal(
    (history.match(/<li class="scan-history-row"/g) || []).length,
    20
  );
  assert.ok(!history.includes("<strong>DN-1</strong>"));
  assert.ok(history.indexOf("DN-22") < history.indexOf("DN-21"));
  assert.match(history, /Customer &lt;unsafe&gt;/);
  assert.match(state.element(".scan-session-summary").markup, /22 completed/);
});

test("verified duplicate scans are warnings, not successes or generic failures", async () => {
  const state = await screen();
  sendScan(state, "VUNA-DN-1:DN-EXISTING:signature");
  await flush();
  state.fail({ responseJSON: { exc_type: "DeliveryNoteAlreadyScannedError" } });
  await flush();
  assert.match(state.element(".scan-result").markup, /scan-feedback-warning/);
  assert.match(
    state.element(".scan-result").markup,
    /Already dispatched. No change made/
  );
  assert.match(state.element(".scan-history").markup, /DN-EXISTING/);
  assert.equal(
    state.element(".scan-session-summary").markup,
    "0 completed · 1 unchanged · 0 failed"
  );
  sendScan(state, "INVALID");
  await flush();
  state.fail();
  await flush();
  assert.match(state.element(".scan-result").markup, /scan-feedback-error/);
  assert.equal(
    state.element(".scan-session-summary").markup,
    "0 completed · 1 unchanged · 1 failed"
  );
});

test("capture feedback is synchronous, queued rows are not counted as confirmed and typing remains available", async () => {
  const state = await screen();
  const input = state.element(".scanner-input");
  input.val("VUNA-DN-1:FIRST:signature");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  assert.match(state.element(".scan-capture").markup, /Captured FIRST/);
  assert.match(state.element(".scan-history").markup, /Captured/);
  assert.equal(
    state.element(".scan-session-summary").markup,
    "0 completed · 0 unchanged · 0 failed"
  );
  await flush();
  input.val("VUNA-DN-1:SECOND:signature");
  input.handlers.keydown({ key: "Enter", preventDefault() {} });
  assert.equal(input.properties.disabled, false);
  assert.match(state.element(".scan-history").markup, /Queued/);
  assert.match(
    state.element(".scan-readiness").markup,
    /2 awaiting confirmation/
  );
  assert.equal(state.calls.length, 1);
  state.complete({ delivery_note: "FIRST", status: "Dispatched" });
  await flush();
  assert.equal(state.calls.length, 2);
  assert.equal(
    state.element(".scan-session-summary").markup,
    "1 completed · 0 unchanged · 0 failed"
  );
  state.complete({ delivery_note: "SECOND", status: "Dispatched" });
  await flush();
  assert.equal(
    state.element(".scan-session-summary").markup,
    "2 completed · 0 unchanged · 0 failed"
  );
  assert.equal(state.element(".scan-capture").markup, "");
});

test("repeated pending tokens make one request but a later deliberate rescan still reaches the server", async () => {
  const state = await screen();
  sendScan(state, "VUNA-DN-1:FIRST:signature");
  await flush();
  sendScan(state, "VUNA-DN-1:FIRST:signature");
  assert.match(state.element(".scan-capture").markup, /already queued/);
  assert.match(
    state.element(".scan-readiness").markup,
    /1 awaiting confirmation/
  );
  state.complete({ delivery_note: "FIRST", status: "Dispatched" });
  await flush();
  assert.equal(state.calls.length, 1);
  sendScan(state, "VUNA-DN-1:FIRST:signature");
  await flush();
  assert.equal(state.calls.length, 2);
  state.fail({ responseJSON: { exc_type: "DeliveryNoteAlreadyScannedError" } });
  await flush();
  assert.equal(
    state.element(".scan-session-summary").markup,
    "1 completed · 1 unchanged · 0 failed"
  );
});

let time = 1000;
function sendScan(state, value, options = {}) {
  let prevented = false;
  for (const key of [...value, "Enter"]) {
    time += options.gap || 5;
    state.emit("keydown", {
      key,
      timeStamp: time,
      target: options.target,
      preventDefault() {
        prevented = true;
      },
      stopPropagation() {},
      ...options,
    });
  }
  return prevented;
}

test("unfocused scanner captures Enter before buttons activate and queues rapid scans", async () => {
  const state = await screen();
  assert.ok(sendScan(state, "VUNA-DN-1:FIRST:signature"));
  sendScan(state, "VUNA-DN-1:SECOND:signature");
  await flush();
  assert.equal(state.calls.length, 1);
  state.complete();
  await flush();
  assert.equal(state.calls.length, 2);
  assert.equal(state.calls[1].args.token, "VUNA-DN-1:SECOND:signature");
  state.complete();
  await flush();
  // Background detection should not steal focus from the user's current control.
  assert.equal(state.element(".scanner-input").focuses, 1);
});

test("ordinary typing, shortcuts, editable targets, and dialogs never trigger dispatch", async () => {
  const state = await screen();
  assert.equal(sendScan(state, "NORMAL", { gap: 150 }), false);
  assert.equal(sendScan(state, "SHORTCUT", { ctrlKey: true }), false);
  assert.equal(sendScan(state, "REPEATED", { repeat: true }), false);
  assert.equal(
    sendScan(state, "EDITING", { target: { closest: () => ({}) } }),
    false
  );
  state.document.activeElement = { closest: () => ({}) };
  assert.equal(sendScan(state, "SEARCH"), false);
  state.document.activeElement = null;
  state.element(
    ".modal:visible, [role='dialog']:visible, [role='alertdialog']:visible, dialog[open]"
  ).length = 1;
  assert.equal(sendScan(state, "DIALOG"), false);
  await flush();
  assert.equal(state.calls.length, 0);
});

test("leaving the page removes listeners and drops queued scans without replay on return", async () => {
  const state = await screen();
  sendScan(state, "FIRST");
  sendScan(state, "SECOND");
  await flush();
  state.visibility(false);
  state.element("wrapper").handlers.hide();
  assert.equal(state.listeners.get("keydown").size, 0);
  state.complete();
  await flush();
  assert.equal(state.calls.length, 1);
  state.visibility(true);
  state.element("wrapper").handlers.show();
  state.element("wrapper").handlers.show();
  assert.equal(state.listeners.get("keydown").size, 1);
  sendScan(state, "THIRD");
  await flush();
  assert.equal(state.calls.length, 2);
  state.complete();
  await flush();
});

test("blur clears an unfinished scan and hidden pages ignore keyboard input", async () => {
  const state = await screen();
  state.emit("keydown", { key: "A", timeStamp: 100 });
  state.emit("blur");
  state.emit("keydown", { key: "Enter", timeStamp: 110 });
  state.document.hidden = true;
  assert.equal(sendScan(state, "HIDDEN"), false);
  await flush();
  assert.equal(state.calls.length, 0);
});
