// ContractGuard UI. Plain ES module, no build step. All data is rendered with textContent (never innerHTML),
// so contract text sent by CI can't inject markup.

const TOKEN_KEY = "contractguard.token";
const view = document.getElementById("view");
const tokenDialog = document.getElementById("token-dialog");
const tokenInput = document.getElementById("token-input");

// ---- tiny DOM helper --------------------------------------------------------------------------------
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const badge = (severity) => h("span", { class: `badge ${severity}` }, severity);
const fmtDate = (s) => (s ? new Date(s).toLocaleString() : "—");

// ---- API ---------------------------------------------------------------------------------------------
class ApiError extends Error {
  constructor(status, body) {
    super(body?.error?.message || `HTTP ${status}`);
    this.status = status;
    this.code = body?.error?.code;
    this.details = body?.error?.details;
    this.correlationId = body?.error?.correlationId;
  }
}

function askForToken() {
  tokenInput.value = sessionStorage.getItem(TOKEN_KEY) || "";
  tokenDialog.returnValue = "";
  return new Promise((resolve) => {
    tokenDialog.addEventListener("close", () => resolve(tokenDialog.returnValue === "save"), { once: true });
    tokenDialog.showModal();
  });
}
// Save is the form's only submit button, so pressing Enter saves too.
document.getElementById("token-form").addEventListener("submit", () => {
  sessionStorage.setItem(TOKEN_KEY, tokenInput.value.trim());
});
document.getElementById("token-cancel").addEventListener("click", () => tokenDialog.close("cancel"));
document.getElementById("token-button").addEventListener("click", async () => {
  if (await askForToken()) route();
});

async function api(path, { method = "GET", body } = {}, retried = false) {
  const headers = { Accept: "application/json" };
  const token = sessionStorage.getItem(TOKEN_KEY);
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await res.json().catch(() => null);
  if (res.status === 401 && !retried) {
    if (await askForToken()) return api(path, { method, body }, true);
  }
  if (!res.ok) throw new ApiError(res.status, data);
  return data;
}

function errorBox(err) {
  let detail = null;
  if (Array.isArray(err.details)) detail = err.details.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ");
  return h(
    "div",
    { class: "error-box", role: "alert" },
    err.message,
    detail && h("small", {}, detail),
    err.correlationId && h("small", {}, `Correlation ID: ${err.correlationId}`),
  );
}

async function load(container, fn) {
  container.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  try {
    container.replaceChildren(...[await fn()].flat());
  } catch (err) {
    container.replaceChildren(errorBox(err));
  }
}

let servicesCache = null;
async function serviceNames() {
  if (!servicesCache) servicesCache = (await api("/services")).map((s) => s.name);
  return servicesCache;
}

// ---- shared rendering --------------------------------------------------------------------------------
function summaryRow(summary) {
  return h(
    "div",
    { class: "summary" },
    h("span", { class: "badge breaking" }, `${summary.breaking} breaking`),
    h("span", { class: "badge warning" }, `${summary.warning} warning`),
    h("span", { class: "badge info" }, `${summary.info} info`),
  );
}

function changeList(changes, { showVersion = false } = {}) {
  if (!changes.length) return h("div", { class: "empty" }, "No changes.");
  return h(
    "div",
    {},
    changes.map((c) =>
      h(
        "div",
        { class: "change" },
        badge(c.severity),
        h("div", {}, c.endpoint && h("span", { class: "endpoint" }, c.endpoint), c.endpoint && " — ", c.message),
        h(
          "div",
          { class: "meta" },
          showVersion && `v${c.version} · `,
          c.location,
          c.impactedConsumers?.length > 0 && [" · affects ", h("span", { class: "consumer" }, c.impactedConsumers.join(", "))],
        ),
      ),
    ),
  );
}

// ---- pages -------------------------------------------------------------------------------------------
function servicesPage() {
  const body = h("div", { class: "panel" });
  load(body, async () => {
    const services = await api("/services");
    servicesCache = services.map((s) => s.name);
    if (!services.length) {
      return h("div", { class: "empty" }, "No contracts registered yet. CI registers them with POST /contracts.");
    }
    return h(
      "table",
      {},
      h("thead", {}, h("tr", {}, ["Service", "Owner", "Latest version", "Registered", "Consumers"].map((t) => h("th", {}, t)))),
      h(
        "tbody",
        {},
        services.map((s) =>
          h(
            "tr",
            {},
            h("td", {}, h("a", { href: `#/services/${encodeURIComponent(s.name)}` }, s.name)),
            h("td", {}, s.owner || h("span", { class: "muted" }, "—"), s.ownerEmail && h("div", { class: "muted" }, s.ownerEmail)),
            h("td", {}, s.latestVersion ? h("code", {}, s.latestVersion) : "—"),
            h("td", { class: "muted" }, fmtDate(s.latestRegisteredAt)),
            h("td", {}, Object.keys(s.httpConsumers || {}).join(", ") || h("span", { class: "muted" }, "none declared")),
          ),
        ),
      ),
    );
  });
  return [h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Services"), h("div", { class: "muted" }, "Every service that has registered an API contract."))), body];
}

function servicePage(name) {
  const versions = h("div", { class: "panel" });
  const changes = h("div", { class: "panel" });
  let severity = "breaking";

  load(versions, async () => {
    const rows = await api(`/services/${encodeURIComponent(name)}/versions`);
    return [
      h("h2", {}, "Versions"),
      h(
        "table",
        {},
        h("thead", {}, h("tr", {}, ["Version", "Git SHA", "Branch", "Registered", "Breaking", "Warnings"].map((t) => h("th", {}, t)))),
        h(
          "tbody",
          {},
          rows.map((v) =>
            h(
              "tr",
              {},
              h("td", {}, h("code", {}, v.version)),
              h("td", {}, v.gitSha ? h("code", {}, v.gitSha.slice(0, 12)) : "—"),
              h("td", {}, v.branch || "—"),
              h("td", { class: "muted" }, fmtDate(v.createdAt)),
              h("td", { class: "num" }, v.breaking > 0 ? badge("breaking") : "0", v.breaking > 0 ? ` ${v.breaking}` : ""),
              h("td", { class: "num" }, v.warnings),
            ),
          ),
        ),
      ),
    ];
  });

  const list = h("div", {});
  const tabs = h("div", { class: "tabs" });
  const renderTabs = () =>
    tabs.replaceChildren(
      ...[["breaking", "Breaking"], ["warning", "Warnings"], ["", "All"]].map(([value, label]) =>
        h("button", { type: "button", class: severity === value ? "active" : "", onclick: () => { severity = value; renderTabs(); loadChanges(); } }, label),
      ),
    );
  const loadChanges = () =>
    load(list, async () => {
      const q = severity ? `?severity=${severity}` : "";
      return changeList(await api(`/services/${encodeURIComponent(name)}/changes${q}`), { showVersion: true });
    });
  renderTabs();
  loadChanges();
  changes.append(h("h2", {}, "Change history"), tabs, list);

  return [
    h("div", { class: "page-head" }, h("div", {}, h("div", {}, h("a", { href: "#/services" }, "← Services")), h("h1", {}, name))),
    versions,
    changes,
  ];
}

function diffPage() {
  let mode = "service";
  const form = h("form", { class: "panel" });
  const result = h("div", {});
  const serviceSelect = h("select", { id: "diff-service" });
  const oldSpec = h("textarea", { class: "code", id: "old-spec", placeholder: "openapi: 3.1.0\npaths: ..." });
  const newSpec = h("textarea", { class: "code", id: "new-spec", placeholder: "openapi: 3.1.0\npaths: ...", required: true });
  const consumers = h("textarea", { class: "code", id: "consumers", placeholder: "http_consumers:\n  tracking-service:\n    - GET /shipments/{id}", style: "min-height:90px" });
  const submit = h("button", { class: "primary", type: "submit" }, "Compare");

  serviceNames().then((names) => serviceSelect.replaceChildren(...names.map((n) => h("option", { value: n }, n)))).catch(() => {});

  const oldField = h("div", { class: "field" });
  const tabs = h("div", { class: "tabs" });
  const renderMode = () => {
    tabs.replaceChildren(
      h("button", { type: "button", class: mode === "service" ? "active" : "", onclick: () => { mode = "service"; renderMode(); } }, "Against a registered service"),
      h("button", { type: "button", class: mode === "specs" ? "active" : "", onclick: () => { mode = "specs"; renderMode(); } }, "Two specs"),
    );
    oldField.replaceChildren(
      ...(mode === "service"
        ? [h("label", { for: "diff-service" }, "Compare with the latest registered contract of"), serviceSelect]
        : [h("label", { for: "old-spec" }, "Old spec (YAML or JSON)"), oldSpec]),
    );
  };
  renderMode();

  form.append(
    tabs,
    h("div", { class: "grid2" }, oldField, h("div", { class: "field" }, h("label", { for: "new-spec" }, "New spec (YAML or JSON)"), newSpec)),
    h("div", { class: "field" }, h("label", { for: "consumers" }, "consumers.yaml (optional; defaults to the registered one)"), consumers),
    h("div", { class: "row end" }, submit),
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = { newSpec: newSpec.value };
    if (mode === "service") body.service = serviceSelect.value;
    else body.oldSpec = oldSpec.value;
    if (consumers.value.trim()) body.consumers = consumers.value;
    submit.disabled = true;
    try {
      await load(result, async () => {
        const r = await api("/diff", { method: "POST", body });
        return h(
          "div",
          { class: "panel" },
          h("div", { class: `verdict ${r.hasBreakingChanges ? "bad" : "good"}` }, r.hasBreakingChanges ? "Breaking changes: coordinate with consumers before merging." : "No breaking changes."),
          r.baseVersion && h("div", { class: "muted" }, `Compared with registered version ${r.baseVersion}`),
          summaryRow(r.summary),
          changeList(r.changes),
        );
      });
    } finally {
      submit.disabled = false;
    }
  });

  return [h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Diff"), h("div", { class: "muted" }, "Rule-based breaking-change check. Nothing is stored."))), form, result];
}

function askPage() {
  const question = h("input", { id: "question", placeholder: "Which breaking changes affect tracking-service?", required: true, minlength: 3 });
  const serviceSelect = h("select", { id: "ask-service" }, h("option", { value: "" }, "All services"));
  const submit = h("button", { class: "primary", type: "submit" }, "Ask");
  const result = h("div", {});
  serviceNames().then((names) => serviceSelect.append(...names.map((n) => h("option", { value: n }, n)))).catch(() => {});

  const form = h(
    "form",
    { class: "panel" },
    h("div", { class: "field" }, h("label", { for: "question" }, "Question"), question),
    h("div", { class: "row" }, h("div", { style: "flex:1" }, serviceSelect), submit),
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    submit.disabled = true;
    try {
      await load(result, async () => {
        const body = { question: question.value };
        if (serviceSelect.value) body.service = serviceSelect.value;
        return renderAnswer(await api("/ask", { method: "POST", body }));
      });
    } finally {
      submit.disabled = false;
    }
  });

  return [h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Ask"), h("div", { class: "muted" }, "Answers from the registered contracts and change history, with citations."))), form, result];
}

function renderAnswer(r) {
  const cited = new Set(r.citations.map((c) => c.sourceIndex));
  const answer = h(
    "div",
    { class: "panel" },
    h("h2", {}, "Answer"),
    r.answerError &&
      h("div", { class: "answer-error" }, r.answerError.replace(/\.?$/, "."), r.sources.length ? " The most relevant sources are below." : ""),
    r.answer && h("div", { class: "answer" }, r.answer),
    r.citations.length > 0 &&
      h(
        "ul",
        { class: "quotes" },
        r.citations.map((c) => h("li", {}, h("a", { href: `#source-${c.sourceIndex}`, onclick: (e) => { e.preventDefault(); openSource(c.sourceIndex); } }, `[${c.sourceIndex + 1}]`), " ", c.citedText)),
      ),
    r.model && h("div", { class: "muted", style: "font-size:12px;margin-top:10px" }, `Model: ${r.model}`),
  );
  const sources = h(
    "div",
    { class: "panel" },
    h("h2", {}, `Sources (${r.sources.length})`),
    r.sources.map((s) =>
      h(
        "details",
        { class: `source${cited.has(s.index) ? " cited" : ""}`, id: `source-${s.index}` },
        h(
          "summary",
          {},
          h("span", { class: "badge neutral" }, `[${s.index + 1}]`),
          h("span", { class: "title" }, s.title),
          h("span", { class: "badge neutral" }, s.kind),
          h("code", {}, `v${s.version}`),
        ),
        h("pre", {}, s.content),
      ),
    ),
  );
  return [answer, sources];
}

function openSource(index) {
  const el = document.getElementById(`source-${index}`);
  if (el) { el.open = true; el.scrollIntoView({ behavior: "smooth", block: "center" }); }
}

// ---- router ------------------------------------------------------------------------------------------
function route() {
  const hash = location.hash.replace(/^#\/?/, "");
  const [page, ...rest] = hash.split("/");
  let nodes;
  if (page === "services" && rest.length) nodes = servicePage(decodeURIComponent(rest.join("/")));
  else if (page === "diff") nodes = diffPage();
  else if (page === "ask") nodes = askPage();
  else nodes = servicesPage();
  const active = ["diff", "ask"].includes(page) ? page : "services";
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === active));
  view.replaceChildren(...nodes);
}
window.addEventListener("hashchange", route);
route();
