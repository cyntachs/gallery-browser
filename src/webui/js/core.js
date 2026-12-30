/* ===========================================================================
 * Program  : Gallery Browser — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * core.js — shared foundation of the Gallery Browser UI.
 *
 * Holds everything used by more than one of the other modules:
 *   - shared DOM refs and the page constant
 *   - the single app state object, server info, and synced UI settings
 *   - URL builders, the fetch wrapper, formatters, the video-duration store
 *   - the client-side filter/sort helpers (visible() is memoized)
 *   - the status bar (updateStatus) and the "previews generating" counter
 *
 * The other modules each own one feature and build on this one:
 *   media.js     <video>/<audio> teardown + hover previews
 *   cards.js     grid card building and rendering
 *   browse.js    navigation, loading, breadcrumbs, history, preview polling
 *   lightbox.js  full-size viewer
 *   app.js       entry point: event wiring, settings, root change, boot
 *
 * This module has no imports of its own — it is the bottom of the
 * dependency graph, so the graph stays acyclic.
 * ========================================================================== */

/* ---------------- shared DOM refs / constants ---------------- */

/* Small querySelector helper used across all modules. */
export const qs = sel => document.querySelector(sel);

/* The status line under the header (kept current by updateStatus()). */
export const statusEl = qs("#status");

/* Gallery page size: how many entries to fetch per /api/gallery request. */
export const PAGE = 300;

/* ---------------- app state ----------------
 * One mutable object the entire UI reads from. Every module mutates its
 * fields in place (never reassigns it), so all modules always see the same
 * object:
 *   mode     "browse" (folder listing) or "gallery" (flat media listing)
 *   path     folder path relative to root (browse mode)
 *   entries  entries loaded so far (folders + media, or gallery pages)
 *   total    total gallery entries (server-side count)
 *   filter   search box contents ("" = filter off)
 *   sort     sort key: name | ctime | size | kind | duration
 *   direction sort direction: 1 ascending, -1 descending
 *   kind     gallery kind filter: all | image | video
 *   loading  loadMore() in-flight guard (gallery mode)
 *   lightbox_list    lightbox: list being shown (null = closed)
 *   lightbox_index   lightbox: current index in the list
 */
export const state = {
  mode: "browse", path: "", entries: [], total: 0,
  filter: "", sort: "name", direction: 1, kind: "all",
  loading: false, lightbox_list: null, lightbox_index: -1,
};

/* Server info (root dir, ffmpeg availability, …). Filled at boot and
 * refreshed on root change via setInfo() — import bindings are read-only,
 * so modules must not assign to `info` directly; setInfo() replaces its
 * contents in place instead. */
export const info = { ffmpeg: false, root_dir: "" };
export function setInfo(data){
  // Guard: a 200-with-unparseable-body (or a proxied/intercepted response)
  // makes api() resolve to null. Object.assign() would then silently leave
  // `info` EMPTY — and updateStatus() would falsely claim "no ffmpeg" even
  // though the server has it. Fail loudly instead; boot() turns it into a
  // clear status-bar error and stops (the app can't work without info).
  if(!data || typeof data !== "object") throw new Error("bad /api/info response");
  for(const key of Object.keys(info)) delete info[key];
  Object.assign(info, data);
}

/* UI settings, synced with the server and persisted in config.json.
 * Only mutated in place (Object.assign / property writes), never
 * reassigned. */
export const settings = {
  preserve_scroll: false,
  full_path_header: true,
  folder_preview: true,
};

/* ---------------- URL builders ----------------
 * Every server URL goes through these, so the query-string format lives in
 * exactly one place. */

/* The full file (lightbox, hover previews, image fallback). */
export function fileUrl(rel){ return "/file?path=" + encodeURIComponent(rel); }

/* Generated or pass-through thumbnail (image/video tiles). `width`
 * optionally requests a width in px (the server then downscales even small
 * images — for a tile the pixel size, not the file size, is what matters). */
export function thumbUrl(rel, width){
  return "/thumb?path=" + encodeURIComponent(rel) + (width ? "&w=" + width : "");
}

/* One composite JPEG per folder tile: the server composites the folder's
 * up-to-4 newest frames into a single 16:10 image — one request per tile
 * instead of four, and a few KB even when the originals are huge. */
export function previewUrl(rel){ return "/preview?path=" + encodeURIComponent(rel); }

/* ---------------- fetch wrapper ----------------
 * fetch + JSON parse + error handling in one place:
 *   - non-2xx         → throws Error with the server's message (body.error)
 *                       or the status text
 *   - 2xx with JSON   → returns the parsed body
 *   - 2xx without JSON → returns null (callers that don't need a body)
 */
export async function api(url, opts){
  const response = await fetch(url, opts);
  let body = null;
  try { body = await response.json(); } catch(err){}
  if(!response.ok) throw new Error((body && body.error) || response.statusText);
  return body;
}

/* ---------------- formatters ---------------- */

/* Human-readable byte size: "" for 0/undefined, else "123 B" / "4.5 MB". */
export function fmtSize(bytes){
  if(!bytes) return "";
  const units = ["B","KB","MB","GB","TB"]; let unitIndex = 0;
  while(bytes >= 1024 && unitIndex < units.length-1){ bytes /= 1024; unitIndex++; }
  return (unitIndex ? bytes.toFixed(1) : bytes) + " " + units[unitIndex];
}

/* Localized "medium date + short time" from a Unix timestamp (seconds). */
export function fmtDate(timestamp){
  return new Date(timestamp * 1000).toLocaleString([], {dateStyle:"medium", timeStyle:"short"});
}

/* Video length from seconds: "m:ss", or "h:mm:ss" for an hour or more. */
export function fmtDuration(seconds){
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const mm = String(minutes).padStart(hours ? 2 : 1, "0");
  const ss = String(secs).padStart(2, "0");
  return (hours ? hours + ":" : "") + mm + ":" + ss;
}

/* ---------------- video durations ----------------
 * Video lengths live in a small client-side store (rel → seconds) filled
 * from two sources: the `dur` field the server embeds on entries whose
 * length is already in its durations DB, and POST /api/durations —
 * cards.js batch-fetches the videos of the cards it renders and records
 * the answers here. durVersion counts store changes; the visible() memo
 * key carries it, so a length that arrives after the first render
 * invalidates the memo and a duration-sorted grid re-renders in order. */
export const durations = new Map();
let durVersion = 0;

/* Record one resolved length (seconds); bumps the memo version. */
export function setDuration(rel, seconds){
  if(durations.get(rel) === seconds) return;
  durations.set(rel, seconds);
  durVersion++;
}

/* The length in seconds to show for an entry, or null when nothing knows
 * it yet: the store (live updates from the batch fetch) wins over the
 * server-embedded `dur` (which is a snapshot from fetch time). Only
 * videos have a duration; a non-positive value counts as unknown. */
export function videoDuration(entry){
  if(!entry || entry.kind !== "video") return null;
  const seconds = durations.has(entry.rel) ? durations.get(entry.rel) : entry.dur;
  return typeof seconds === "number" && seconds > 0 ? seconds : null;
}

/* Sort value for "duration": the length in seconds, -1 for everything
 * without a known one (images, folders, unprobed/failed videos) so those
 * cluster together and flip with the direction — the same rule the
 * server's sort_gallery() applies. */
function durSortValue(entry){
  const seconds = videoDuration(entry);
  return seconds === null ? -1 : seconds;
}

/* ---------------- filter / sort helpers ----------------
 *
 * cmpEntries(entryA, entryB, sortKey, direction)
 *   Compare two entries by the selected sort key: "name" (case-insensitive),
 *   "size" (folders treated as -1 so they sort first), "kind" (type then
 *   name), "duration" (video length; everything without a known length
 *   clusters at -1 and flips with the direction), otherwise creation date
 *   (falling back to mtime). Ties fall back to name so the order is
 *   deterministic; `direction` flips the result.
 *
 * visible()
 *   The entries to render right now: state.entries with the search filter
 *   applied, then (browse mode only) sorted client-side, folders first. In
 *   gallery mode the server already sorted the list, so only the filter is
 *   applied.
 */
export function cmpEntries(entryA, entryB, sortKey, direction){
  let result = 0;
  if(sortKey === "name") result = entryA.name.localeCompare(entryB.name, undefined, {sensitivity:"base"});
  else if(sortKey === "size") result = (entryA.kind==="dir"?-1:entryA.size) - (entryB.kind==="dir"?-1:entryB.size);
  else if(sortKey === "kind") result = (entryA.kind+entryA.name).localeCompare(entryB.kind+entryB.name);
  else if(sortKey === "duration") result = durSortValue(entryA) - durSortValue(entryB);
  else result = (entryA.ctime||entryA.mtime) - (entryB.ctime||entryB.mtime);
  if(result === 0) result = entryA.name.localeCompare(entryB.name);
  return result * direction;
}
/* name_l (the lower-cased name) is computed once per entry OBJECT and
 * cached on it (perf C3): the server deliberately keeps name_l off the
 * wire, so each entry used to pay toLowerCase() again on every
 * filter/sort pass. Entries arrive as fresh objects with every fetch,
 * so the per-object cache can never go stale. */
export function entryNameL(entry){
  if(entry.name_l === undefined) entry.name_l = entry.name.toLowerCase();
  return entry.name_l;
}
/* visible() is called on every grid re-render AND on every card click
 * (the lightbox's list), so the result is memoized: valid while the
 * entries array (identity), the filter, the sort key/direction/mode and
 * the duration-store version are unchanged. Every code path that changes
 * the entry list REASSIGNS state.entries (load, appendEntries — nothing
 * mutates it in place), so identity is a safe key; durVersion covers the
 * one input that changes without touching the array (a batch fetch
 * resolving lengths). This keeps repeated renders (debounced filter
 * keystrokes, the preview-warm-up re-render, clicks) from paying the
 * O(n log n) localeCompare sort again. */
let memoEntries = null, memoKey = "\u0000", memoList = null;
export function visible(){
  const key = state.filter + "|" + state.sort + "|" + state.direction + "|"
    + state.mode + "|" + durVersion;
  if(memoEntries === state.entries && memoKey === key) return memoList;
  const filterLower = state.filter.toLowerCase();
  let list = state.entries;
  if(filterLower) list = list.filter(entry => entryNameL(entry).includes(filterLower));
  if(state.mode === "gallery"){
    memoEntries = state.entries; memoKey = key; memoList = list;
    return list;               // already sorted server-side
  }
  list = list.slice().sort((entryA, entryB) => {
    const dirDiff = (entryA.kind === "dir") - (entryB.kind === "dir");
    if(dirDiff !== 0) return dirDiff;
    return cmpEntries(entryA, entryB, state.sort, state.direction);
  });
  memoEntries = state.entries; memoKey = key; memoList = list;
  return list;
}

/* Drop the visible() memo (perf C2): appendEntries() pushes into
 * state.entries IN PLACE instead of concat()-ing a new array per page, so
 * the array identity the memo keys on no longer changes on pagination —
 * callers that mutate the list in place must call this so the next
 * visible() recomputes. (Normal full loads reassign state.entries and
 * invalidate the memo by themselves.) */
export function invalidateVisible(){
  memoEntries = null; memoKey = "\u0000"; memoList = null;
}

/* ---------------- status bar ----------------
 * updateStatus() composes the line under the header. It lives here (rather
 * than in cards.js) because both cards.js (renderGrid) and browse.js (load)
 * need it — placing it in core.js keeps the module graph acyclic.
 *
 * previewsWarming counts the folder previews the server is still
 * generating. While > 0 the status bar carries a "folder previews generating"
 * note and browse.js polls /api/preview-status; when it reaches 0 the note
 * goes away. (The polling loop itself lives in browse.js.)
 */
export let previewsWarming = 0;

/* The "previews generating…" fragment of the status line ("" when idle). */
export function previewsNote(){
  return previewsWarming > 0 ? "  •  ⏳ folder previews generating (" + previewsWarming + ")…" : "";
}

/* Set the warming counter (count = the server's count) and refresh the status line. */
export function setPreviewsWarming(count){
  previewsWarming = Math.max(0, count | 0);
  updateStatus();
}

/* ---------------- loading state ----------------
 * The non-blocking "working" indicator for slow fetches. Since the browse
 * endpoint stopped walking sub-folders (their preview lists are discovered
 * by the server's warm pool in the background), the only cost of opening a
 * folder is the scandir + sort of the opened folder itself — the indicator
 * covers that residual fetch.
 *
 *   setLoading(true, "…")  → shows the #loading overlay (spinner + text)
 *                            and a "loading…" note in the status bar
 *   setLoading(false)      → hides both
 *
 * The state lives here (not in browse.js) so any module can set it without
 * a new import edge, and updateStatus() can fold the note into the status
 * line. The overlay is pointer-events-none: it reports, never blocks.
 *
 * ⚠ Ownership: the MOST RECENT request owns the indicator. browse.js only
 *   clears it when its request id is still current (reqSeq guard), so a
 *   slow stale response can't hide the indicator of a newer request that
 *   is still in flight.
 */
export let loading = false;
export let loadingText = "";

/* Show/hide the loading overlay + status-bar note. `text` is the label
 * shown next to the spinner (e.g. "Opening photos…"). */
export function setLoading(on, text){
  loading = !!on;
  loadingText = on ? (text || "Loading…") : "";
  const el = qs("#loading");
  if(el){
    if(loading){
      const labelEl = el.querySelector("[data-loadtext]");
      if(labelEl) labelEl.textContent = loadingText;
      el.hidden = false;
    } else {
      el.hidden = true;
    }
  }
  updateStatus();
}

/* The slim "loading more…" bar for Gallery pagination (browse.js's
 * loadMore) — the overlay is too heavy for the append case. */
export function setMoreLoading(on){
  const el = qs("#loadingmore");
  if(el) el.hidden = !on;
}

/* The "loading…" fragment of the status line ("" when idle). */
export function loadNote(){
  return loading ? "  •  " + loadingText : "";
}

/* Rebuild the status line from the current state. */
export function updateStatus(){
  let statusLine = "";
  if(state.mode === "gallery"){
    const word = state.kind === "image" ? "images"
      : state.kind === "video" ? "videos" : "media files";
    statusLine = state.total.toLocaleString() + " " + word + " in gallery";
  } else {
    statusLine = state.entries.length + " items";
  }
  if(state.filter) statusLine += "  •  filtered by “" + state.filter + "”";
  if(!info.ffmpeg) statusLine += "  •  no ffmpeg — video posters disabled";
  statusLine += previewsNote();
  statusLine += loadNote();
  statusEl.textContent = statusLine;
}
