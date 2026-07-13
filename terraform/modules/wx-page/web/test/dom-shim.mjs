// Minimal DOM shim for structurally verifying app.js without a browser.
//
// Covers exactly what app.js touches: getElementById/createElement,
// createElementNS (Task 13's hand-rolled SVG charts build a real element
// tree, not innerHTML strings), textContent/innerHTML, classList,
// setAttribute/getAttribute (so a built <path>'s `d`/`stroke` and a built
// <svg>'s `viewBox` are inspectable), children (appendChild), and a style
// object that supports both direct property assignment
// (`el.style.transform = ...`) and `.setProperty()/.getPropertyValue()`
// (used for the --accent custom properties and the UV ring's --deg).
// Anything app.js doesn't use is left out on purpose — this is a
// structural test harness, not a DOM polyfill.

function makeStyle() {
  const store = {};
  return new Proxy(store, {
    get(target, prop) {
      if (prop === "setProperty") return (name, value) => { target[name] = String(value); };
      if (prop === "getPropertyValue") return (name) => target[name] || "";
      return target[prop];
    },
    set(target, prop, value) {
      target[prop] = value;
      return true;
    },
  });
}

class FakeClassList {
  constructor() {
    this._set = new Set();
  }
  add(c) {
    this._set.add(c);
  }
  remove(c) {
    this._set.delete(c);
  }
  toggle(c, force) {
    if (force === undefined) {
      if (this._set.has(c)) this._set.delete(c);
      else this._set.add(c);
    } else if (force) this._set.add(c);
    else this._set.delete(c);
  }
  contains(c) {
    return this._set.has(c);
  }
}

class FakeElement {
  constructor(id, tag = null, ns = null) {
    this.id = id || null;
    this.tagName = tag;
    this.namespaceURI = ns;
    this._text = "";
    this._html = "";
    this._attrs = {};
    this.style = makeStyle();
    this.classList = new FakeClassList();
    this.className = "";
    this.children = [];
  }
  get textContent() {
    return this._text;
  }
  set textContent(v) {
    this._text = v;
    this._html = v;
    this.children = [];
  }
  get innerHTML() {
    return this._html;
  }
  set innerHTML(v) {
    this._html = v;
    this._text = "";
    this.children = [];
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this._attrs[name] = String(value);
    if (name === "class") this.className = String(value);
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
  }
  removeAttribute(name) {
    delete this._attrs[name];
  }
}

export function installDomShim() {
  const elements = new Map();
  const documentElement = new FakeElement("html");

  const fakeDocument = {
    documentElement,
    body: new FakeElement("body"),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new FakeElement(id));
      return elements.get(id);
    },
    createElement(tag) {
      return new FakeElement(null, tag ? String(tag).toLowerCase() : null, null);
    },
    createElementNS(ns, tag) {
      return new FakeElement(null, tag ? String(tag).toLowerCase() : null, ns);
    },
    addEventListener() {},
  };

  globalThis.document = fakeDocument;
  globalThis.window = { addEventListener() {} };
  globalThis.location = { search: "" };

  return { document: fakeDocument, elements };
}

// A controllable fake EventSource: tests fire .onopen()/.onmessage()/.onerror()
// by hand rather than driving a real network connection. Every instance is
// recorded so a test can assert previous instances were closed before a new
// one was created (i.e. no leaked EventSource objects).
export class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.closed = false;
    FakeEventSource.instances.push(this);
  }
  close() {
    this.closed = true;
  }
}
FakeEventSource.instances = [];

// Fake timers: setTimeout/setInterval are captured instead of scheduled for
// real, so backoff/jitter and the mock-jitter interval can be driven by hand
// without the test actually waiting seconds.
export function installFakeTimers() {
  let nextId = 1;
  const timers = new Map();

  globalThis.setTimeout = (fn, delay) => {
    const id = nextId++;
    timers.set(id, { fn, delay, kind: "timeout" });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    timers.delete(id);
  };
  globalThis.setInterval = (fn, delay) => {
    const id = nextId++;
    timers.set(id, { fn, delay, kind: "interval" });
    return id;
  };
  globalThis.clearInterval = (id) => {
    timers.delete(id);
  };

  return {
    timers,
    // Most recently scheduled timer of a given kind (or any kind).
    last(kind) {
      let found = null;
      for (const [id, t] of timers) {
        if (!kind || t.kind === kind) found = { id, ...t };
      }
      return found;
    },
    fire(id) {
      const t = timers.get(id);
      if (t) t.fn();
    },
  };
}
