// Podcast Requests. The address after # says what is shown: nothing (Discover), yours, chart=<key> or q=<search>.
// Everything that comes from Apple or a feed goes on the page as text, never as HTML.
const $ = (id) => document.getElementById(id);
const { person, country } = document.body.dataset;
const ROW = 20; // podcasts in a row; Explore All has the rest
const STATUS = { added: "Added", processing: "Processing", available: "Available", removed: "Removed" };
const GROUPS = [
  ["On the way", ["added", "processing"]],
  ["Available", ["available"]],
  ["Removed", ["removed"]],
];
const ICONS = { plus: "M5 12h14M12 5v14", prev: "m15 18-6-6 6-6", next: "m9 18 6-6-6-6" };

const charts = new Map(); // key -> the answer being waited for, or had
const asked = new Map(); // what was requested on this page: apple_id -> status
let chartList;
let shown = 0; // goes up with each view, so a slow answer doesn't land on the next one

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name in node) node[name] = value;
    else node.setAttribute(name, value);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

class Problem extends Error {} // one written to be read on the page

/** Asks the plugin. Each call says whose page this is, in case someone else has signed in since. */
async function call(path, query = {}, body) {
  let res;
  try {
    res = await fetch(`api/${path}?${new URLSearchParams({ ...query, person })}`, body && {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new Problem("Couldn't reach Silo. Check your connection.");
  }
  if (res.status === 401) throw new Problem("Your visit timed out. Go back to Silo and open this page again.");
  const answer = await res.json().catch(() => null);
  if (!res.ok || !answer) throw new Problem(answer?.error ?? "Something went wrong. Try again in a moment.");
  return answer;
}

const reason = (e) => {
  if (e instanceof Problem) return e.message;
  console.error(e);
  return "Something went wrong. Reload the page.";
};

let toastTimer;
function toast(text, error = false) {
  clearTimeout(toastTimer);
  $("toast").textContent = text;
  $("toast").className = error ? "error" : "";
  toastTimer = setTimeout(() => ($("toast").textContent = ""), 6000);
}

// ---- podcasts ----------------------------------------------------------------------

const statusOf = (show) => asked.get(show.apple_id) ?? show.status;
const canAsk = (show) => show.apple_id > 0 && [null, "", "removed"].includes(statusOf(show));

function art(show, size) {
  const letter = (show.name.replace(/^the /i, "").match(/[\p{L}\p{N}]/u)?.[0] ?? "?").toUpperCase();
  const box = el("span", { className: "art", ariaHidden: "true" }, letter);
  if (show.image_url?.startsWith("https://")) {
    // Apple makes any size asked for
    const src = show.image_url.replace(/\/600x600(bb\.\w+)$/, `/${size}x${size}$1`);
    const img = el("img", { alt: "", loading: "lazy", decoding: "async", src });
    img.onerror = () => img.remove();
    box.append(img);
  }
  return box;
}

function card(show) {
  const node = el("li", { className: "card" });
  node.draw = () => {
    const status = statusOf(show);
    const open = () => openShow(show);
    node.classList.toggle("known", Boolean(status) && status !== "removed");
    node.replaceChildren(
      el("div", { className: "art-box" },
        el("button", { type: "button", className: "art-button", "aria-label": `${show.name}, details`, onclick: open }, art(show, 400)),
        status ? el("span", { className: `pill ${status}` }, STATUS[status] ?? status) : null,
        canAsk(show) ? askButton(show, "ask") : null),
      el("button", { type: "button", className: "name", title: show.name, tabIndex: -1, onclick: open }, show.name),
      el("p", { className: "meta", title: show.genre || show.author }, show.genre || show.author || "Podcast"));
  };
  node.dataset.appleId = show.apple_id;
  node.draw();
  return node;
}

function askButton(show, className) {
  const button = el("button", { type: "button", className: `button ${className}`, "aria-label": `Request ${show.name}` }, icon("plus"), "Request");
  button.onclick = async () => {
    if (button.ariaBusy) return;
    button.ariaBusy = "true";
    button.replaceChildren("Requesting…");
    try {
      const added = await call("requests", {}, { apple_id: show.apple_id });
      asked.set(show.apple_id, added.status);
      toast(`${show.name} added.`);
      refreshCount();
    } catch (e) {
      toast(reason(e), true);
    }
    for (const c of document.querySelectorAll(`[data-apple-id="${show.apple_id}"]`)) c.draw();
    if ($("show").open && $("show").apple === show.apple_id) openShow(show);
  };
  return button;
}

function openShow(show) {
  const status = statusOf(show);
  const dialog = $("show");
  dialog.apple = show.apple_id;
  $("show-art").replaceChildren(art(show, 600));
  $("show-name").textContent = show.name;
  $("show-author").textContent = show.author;
  $("show-meta").textContent = [show.genre, show.episodes ? `${show.episodes.toLocaleString()} ${show.episodes === 1 ? "episode" : "episodes"}` : ""].filter(Boolean).join(" · ");
  $("show-actions").replaceChildren(...[
    status ? el("span", { className: `pill ${status}` }, STATUS[status] ?? status) : null,
    canAsk(show) ? askButton(show, "") : null,
    show.apple_id ? el("a", { className: "button quiet", target: "_blank", rel: "noopener noreferrer", href: `https://podcasts.apple.com/${country}/podcast/id${show.apple_id}` }, "Apple Podcasts") : null,
  ].filter(Boolean));
  if (!dialog.open) dialog.showModal();
}

// ---- views -------------------------------------------------------------------------

const bones = (n) => Array.from({ length: n }, () => el("li", { className: "card bone", ariaHidden: "true" }, el("span", { className: "art" }), el("span", { className: "name" }), el("p", { className: "meta" })));
const head = (title, link) => el("div", { className: "row-head" }, el("h2", {}, title), link);
const note = (text, ...more) => el("div", { className: "note" }, el("p", {}, text), ...more);
const retry = (again) => el("button", { type: "button", className: "button quiet", onclick: again }, "Retry");

function chartOf(key) {
  if (!charts.has(key)) {
    const answer = call(`charts/${encodeURIComponent(key)}`);
    charts.set(key, answer);
    answer.catch(() => charts.delete(key)); // so Retry asks again
  }
  return charts.get(key);
}

/** A row of cards that scrolls sideways, with buttons for a mouse. */
function track(...cards) {
  const list = el("ul", { className: "track" }, ...cards);
  const step = (name, by, label) => el("button", { type: "button", className: `step ${name}`, tabIndex: -1, "aria-label": label, onclick: () => list.scrollBy({ left: by * list.clientWidth * 0.8, behavior: "smooth" }) }, icon(name));
  const prev = step("prev", -1, "Back"), next = step("next", 1, "More");
  const update = () => {
    prev.disabled = list.scrollLeft < 8;
    next.disabled = list.scrollLeft + list.clientWidth > list.scrollWidth - 8;
  };
  list.addEventListener("scroll", update, { passive: true });
  new ResizeObserver(update).observe(list);
  return el("div", { className: "track-box" }, list, prev, next);
}

const coming = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    coming.unobserve(entry.target);
    entry.target.load();
  }
}, { rootMargin: "400px" });

function chartRow({ key, title }) {
  const row = el("section", { className: "row", "aria-label": title });
  row.load = async () => {
    row.replaceChildren(head(title), track(...bones(10)));
    try {
      const { results } = await chartOf(key);
      const shows = results ?? [];
      row.hidden = !shows.length;
      const all = shows.length > ROW ? el("a", { className: "explore", href: `#chart=${key}`, "aria-label": `Explore all: ${title}` }, "Explore all") : null;
      row.replaceChildren(head(title, all), track(...shows.slice(0, ROW).map(card)));
    } catch (e) {
      row.replaceChildren(head(title), note(reason(e), retry(row.load)));
    }
  };
  row.replaceChildren(head(title), track(...bones(10)));
  coming.observe(row);
  return row;
}

async function discover(put) {
  put(...[1, 2, 3].map(() => el("section", { className: "row" }, head("\u00a0"), track(...bones(10)))));
  chartList ??= (await call("charts")).charts;
  put(...chartList.map(chartRow));
}

async function grid(put, title, load, none) {
  const back = el("a", { className: "explore", href: "#" }, "Discover");
  put(head(title, back), el("ul", { className: "grid" }, ...bones(18)));
  const shows = (await load()) ?? [];
  put(head(title, back), shows.length ? el("ul", { className: "grid" }, ...shows.map(card)) : note(none));
}

async function yours(put) {
  put(el("ul", { className: "grid" }, ...bones(6)));
  const shows = await refreshCount();
  if (!shows.length) {
    put(note("No requests yet.", el("a", { className: "button quiet", href: "#" }, "Browse podcasts")));
    return;
  }
  put(...GROUPS.map(([title, states]) => {
    const some = shows.filter((s) => states.includes(s.status));
    return some.length ? el("section", { className: "group", "aria-label": title }, head(title), el("ul", { className: "grid" }, ...some.map(card))) : null;
  }).filter(Boolean));
}

/** Loads this person's requests, and puts how many there are on the tab. */
async function refreshCount() {
  const shows = (await call("requests")).results ?? [];
  for (const s of shows) asked.set(s.apple_id, s.status); // the latest word on each
  $("count").textContent = shows.length;
  $("count").hidden = !shows.length;
  return shows;
}

async function render() {
  const at = new URLSearchParams(location.hash.slice(1));
  const view = at.has("yours") ? "yours" : "discover";
  const mine = ++shown;
  const put = (...nodes) => mine === shown && $("view").replaceChildren(...nodes);
  for (const tab of ["discover", "yours"]) {
    if (tab === view) $(`tab-${tab}`).setAttribute("aria-current", "page");
    else $(`tab-${tab}`).removeAttribute("aria-current");
  }
  const q = at.get("q") ?? "";
  $("q").value = q;
  $("show").close();
  coming.disconnect();
  scrollTo(0, 0);
  try {
    if (view === "yours") await yours(put);
    else if (q) await grid(put, `Results for “${q}”`, async () => (await call("search", { q })).results, "No podcasts found.");
    else if (at.has("chart")) {
      const key = at.get("chart");
      chartList ??= (await call("charts")).charts;
      await grid(put, chartList.find((c) => c.key === key)?.title ?? "Chart", async () => (await chartOf(key)).results, "Nothing here right now.");
    } else await discover(put);
  } catch (e) {
    put(note(reason(e), retry(render)));
  }
}

$("search").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("q").value.trim();
  location.hash = q ? new URLSearchParams({ q }).toString() : "";
  $("q").blur(); // puts a phone's keyboard away
});
$("q").addEventListener("search", () => { if (!$("q").value) location.hash = ""; }); // the box's own clear button
$("show").addEventListener("click", (e) => {
  const box = $("show").getBoundingClientRect();
  const outside = e.target === $("show") && (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom);
  if (outside || e.target.closest("[data-close]")) $("show").close();
});
addEventListener("hashchange", render);
render();
refreshCount().catch(() => {}); // the view says what is wrong
