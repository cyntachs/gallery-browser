/* ===========================================================================
 * Program  : Gallery Browser — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * browse.js — navigation and loading.
 *
 * Owns:
 *   - mode switching (Browse / Gallery) and the header state it drives
 *     (setViewButtons)
 *   - navigate(path) / load() — the only code that talks to /api/browse
 *     and /api/gallery. A request-sequence guard (reqSeq) drops stale
 *     responses so a slow folder can't clobber a newer one
 *   - loadMore() — gallery pagination (triggered by the infinite-scroll
 *     observer in app.js)
 *   - the breadcrumb trail (full path, or folder name only, per settings)
 *   - back/forward history (browse mode only — see section note)
 *   - folder-preview status polling (server side: httpd.py / preview.py)
 *
 * Depends on core.js and cards.js only; cards.js does not import this file
 * (its click action is registered by app.js), so the graph stays acyclic.
 * ========================================================================== */

import { qs, state, settings, api, PAGE, statusEl,
         previewsWarming, setPreviewsWarming,
         setLoading, setMoreLoading } from "./core.js";
import { renderGrid, appendEntries, resetGrid, reprimedPreviews,
         reprimeReady, visiblePreviewRels } from "./cards.js";

/* ---------------- navigation / loading ---------------- */

/* Go to `path` (relative to root, "" = the root) in Browse mode:
 * normalize the path, update the header, record it in history, load it. */
export function navigate(path){
  state.mode = "browse";
  state.path = path.replace(/^\/+/, "").replace(/\/+$/, "");
  setViewButtons();
  pushHistory();
  load();
}

/* Monotonic id handed to every load()/loadMore() call; each response
 * checks it, so a slow stale response never overwrites a newer one. */
let reqSeq = 0;

/* A new view starts at the top unless the user opted into preserving the
 * scroll position (settings.preserve_scroll). */
export function maybeScrollTop(){
  if(!settings.preserve_scroll) window.scrollTo(0, 0);
}

/* Load the current view (Browse: one folder; Gallery: the first page).
 * Also resets the folder-preview warming state and kicks off its check
 * (see the preview section below).
 *
 * While the fetch is in flight the #loading overlay is up (setLoading):
 * on a folder with hundreds of subfolders the server has to scan each of
 * them before /api/browse can answer, so without the overlay the user
 * would see the OLD grid sit there, frozen, for as long as that takes.
 * The overlay is only cleared when THIS request is still the current one
 * (id === reqSeq) — a superseded stale response never touches it, because
 * the newer load() call owns the indicator. */
export async function load(){
  const id = ++reqSeq;
  state.loading = false;
  stopPreviewPolling(); setPreviewsWarming(0);
  setLoading(true, state.mode === "gallery"
    ? "Loading gallery…"
    : "Opening " + (state.path ? state.path.split("/").pop() : "root") + "…");
  try{
    if(state.mode === "gallery"){
      // clear the grid + status first so the old page doesn't linger
      // while the fetch is in flight
      state.entries = [];
      state.total = 0;
      resetGrid();
      const response = await api(`/api/gallery?filter=${encodeURIComponent(state.filter)}&offset=0&limit=${PAGE}&sort=${state.sort}&dir=${state.direction}&kind=${state.kind}`);
      if(id !== reqSeq) return;   // a newer request superseded this one
      state.entries = response.entries;
      state.total = response.total;
    } else {
      const response = await api("/api/browse?path=" + encodeURIComponent(state.path));
      if(id !== reqSeq) return;
      state.entries = response.entries;
    }
    renderGrid();
    if(state.mode === "browse"){
      reprimedPreviews();   // retry previews that 503'd on a previous visit
      renderCrumbs();
    }
    maybeScrollTop();
    setLoading(false);
    if(id === reqSeq) checkPreviewStatus();
  }catch(err){
    if(id === reqSeq){
      setLoading(false);
      statusEl.textContent = "error: " + err.message;
    }
  }
}

/* Fetch the next Gallery page (called by the infinite-scroll observer in
 * app.js). No-ops outside Gallery mode, while a load is in flight, or once
 * all entries have been loaded. While the page fetch is in flight the slim
 * #loadingmore bar is visible (setMoreLoading) so a long fetch at the end
 * of the list is not mistaken for "there is nothing more". */
export async function loadMore(){
  if(state.mode !== "gallery" || state.loading) return;
  if(state.entries.length >= state.total) return;
  state.loading = true;
  setMoreLoading(true);
  const id = reqSeq;
  try{
    const response = await api(`/api/gallery?filter=${encodeURIComponent(state.filter)}&offset=${state.entries.length}&limit=${PAGE}&sort=${state.sort}&dir=${state.direction}&kind=${state.kind}`);
    if(id !== reqSeq) return;
    state.total = response.total;
    appendEntries(response.entries);
  }catch(err){
    if(id === reqSeq) statusEl.textContent = "error: " + err.message;
  }finally{
    setMoreLoading(false);
    state.loading = false;
  }
}

/* Rebuild the breadcrumb trail from state.path.
 * settings.full_path_header: each folder segment is a clickable button
 * (root → … → current); off: only the current folder name is shown.
 * (Also re-run when the full_path_header setting changes, see app.js.) */
export function renderCrumbs(){
  const crumbsEl = qs("#crumbs"); crumbsEl.innerHTML = "";
  if(!settings.full_path_header){
    // compact header: current folder name only
    const name = state.path ? state.path.split("/").pop() : "root";
    const crumbLabel = document.createElement("span");
    crumbLabel.className = "font-semibold text-mist"; crumbLabel.textContent = name;
    crumbLabel.title = state.path || "root";
    crumbsEl.appendChild(crumbLabel);
    return;
  }
  const CRUMB = "max-w-[220px] cursor-pointer truncate whitespace-nowrap rounded-lg"
    + " border-0 bg-transparent px-[7px] py-1 text-[13px] text-dim"
    + " hover:bg-panel2 hover:text-mist";
  const appendCrumb = (label, path, last) => {
    if(path !== null){
      const crumbButton = document.createElement("button");
      crumbButton.className = CRUMB;
      crumbButton.textContent = label;
      crumbButton.onclick = () => navigate(path);
      crumbsEl.appendChild(crumbButton);
    } else {
      const crumbLabel = document.createElement("span");
      crumbLabel.className = "font-semibold text-mist"; crumbLabel.textContent = label;
      crumbsEl.appendChild(crumbLabel);
    }
  };
  if(state.path === ""){ appendCrumb("root", null, true); return; }
  const parts = state.path.split("/");
  let partialPath = "";
  for(let partIndex = 0; partIndex < parts.length; partIndex++){
    partialPath += "/" + parts[partIndex];
    const last = partIndex === parts.length - 1;
    appendCrumb(parts[partIndex], last ? null : partialPath, last);
    if(!last){
      const separatorEl = document.createElement("span");
      separatorEl.className = "text-dim opacity-50"; separatorEl.textContent = "›";
      crumbsEl.appendChild(separatorEl);
    }
  }
}

/* Reflect the current mode in the header: active view button, show the
 * breadcrumbs / kind selector / back-forward buttons per mode.
 * The view buttons are styled with Tailwind utilities; the active one gets
 * the accent background (bg-acc) and the inactive one the dim text. */
export function setViewButtons(){
  const setActive = (selector, active) => {
    const buttonEl = qs(selector);
    buttonEl.classList.toggle("bg-acc", active);
    buttonEl.classList.toggle("text-[#08111f]", active);
    buttonEl.classList.toggle("font-semibold", active);
    buttonEl.classList.toggle("bg-transparent", !active);
    buttonEl.classList.toggle("text-dim", !active);
  };
  setActive("#v-browse", state.mode === "browse");
  setActive("#v-gallery", state.mode === "gallery");
  qs("#crumbs").style.display = state.mode === "browse" ? "" : "none";
  qs("#kindsel").style.display = state.mode === "gallery" ? "" : "none";
  qs(".nav").style.display = state.mode === "browse" ? "" : "none";
  updateNavButtons();
}

/* ---------------- history (back / forward) ----------------
 * A stack of visited Browse folders + an index into it. Deliberately
 * browse-only: Gallery mode has no position to move within, and leaving /
 * returning to Gallery never disturbs your place in the folder tree. */
const history = [];
let historyIndex = -1;

/* Enable/disable the ← → header buttons to match historyIndex. */
function updateNavButtons(){
  if(state.mode === "gallery"){      /* back/forward are browse-only */
    qs("#backbtn").disabled = true;
    qs("#fwdbtn").disabled = true;
    return;
  }
  qs("#backbtn").disabled = !(historyIndex > 0);
  qs("#fwdbtn").disabled = !(historyIndex >= 0 && historyIndex < history.length - 1);
}

/* Record the current folder. Dedupes when it's the same as the last
 * entry; discards any forward entries past the cursor (like a browser). */
export function pushHistory(){
  if(state.mode === "gallery") return;   /* the history stack is browse-only */
  const currentEntry = {mode: "browse", path: state.path};
  const last = history[historyIndex];
  if(last && last.mode === "browse" && last.path === currentEntry.path){
    updateNavButtons(); return;
  }
  history.length = historyIndex + 1;
  history.push(currentEntry);
  historyIndex = history.length - 1;
  updateNavButtons();
}

/* Restore the history entry at index: switch to Browse mode, load its folder. */
function applyHistory(index){
  const entry = history[index];
  if(!entry) return;
  historyIndex = index;
  state.mode = "browse";           /* every history entry is a browse view */
  state.path = entry.path || "";
  setViewButtons();
  load();
}

export function goBack(){
  if(state.mode === "gallery") return;
  if(historyIndex > 0) applyHistory(historyIndex - 1);
}
export function goForward(){
  if(state.mode === "gallery") return;
  if(historyIndex < history.length - 1) applyHistory(historyIndex + 1);
}

/* Forget all history (used after a root change: old paths belong to a
 * different tree and can no longer be loaded). */
export function clearHistory(){
  history.length = 0;
  historyIndex = -1;
  updateNavButtons();
}

/* ---------------- folder-preview generation status ----------------
 * On startup (and on entering a folder) the server builds each folder
 * tile's composite preview in a background thread. While any of them is
 * still generating, the status bar shows a "folder previews generating…"
 * note (setPreviewsWarming, core.js) and pollPreviewStatus() checks
 * /api/preview-status every 2.5 s.
 *
 * The page itself never waits for the previews: it renders as soon as
 * /api/browse returns, and each folder preview fades in as soon as ITS
 * OWN composite is ready (reprimeReady, driven by the per-folder "ready"
 * map), not when every folder on the page is done. Polling stops once the
 * server reports nothing left to build (warming === 0).
 *
 * ⚠ pollPreviewStatus() must NOT call load(): in the steady state warming
 *   is already 0, and load() → checkPreviewStatus() →
 *   pollPreviewStatus() → load() … would loop forever,
 *   re-fetching /api/browse and re-rendering the whole grid constantly.
 *   Re-priming the folder-preview <img> elements (reprimeReady) is
 *   sufficient: the grid structure is unchanged, and each composite is
 *   cached by the time the server reports its folder "ready", so the
 *   <img> request that 503'd before now hits the cache.
 */
let previewPollTimer = null;

/* One poll: refresh the warming counter, fade in any previews that have
 * finished since the last tick, and stop polling once none are left.
 *
 * The response is only applied if the view is still the one it was
 * fetched for: the status map is keyed by folder BASE NAME, so a stale
 * response from a folder you just left could settle tiles of the NEW
 * folder's same-named subfolders as "failed"/"none" (a latched state
 * their own previews would then never recover from). */
async function pollPreviewStatus(){
  if(state.mode !== "browse" || !settings.folder_preview){
    stopPreviewPolling(); setPreviewsWarming(0); return;
  }
  const path = state.path;   // captured for the staleness check below
  const seq = reqSeq;
  // report the visible folder tiles so their composites are generated
  // first (server-side priority queue; capped, comma-joined)
  const vis = visiblePreviewRels().slice(0, 80).join(",");
  try{
    const response = await api("/api/preview-status?path=" + encodeURIComponent(path)
      + (vis ? "&vis=" + encodeURIComponent(vis) : ""));
    if(path !== state.path || seq !== reqSeq) return;   // view changed in flight
    setPreviewsWarming(response.warming);
    // Show each preview as soon as its own composite is ready — don't
    // hold the whole page until every folder on it has finished.
    // state.path (captured above, verified still current) scopes the
    // base-name-keyed status map to THIS folder's direct children.
    reprimeReady(response.folders, state.path);
    if(response.warming === 0) stopPreviewPolling();
  }catch(err){ /* transient error — keep polling on the next tick */ }
}

/* Start (or restart) the 2.5 s poll. */
function startPreviewPolling(){
  stopPreviewPolling();
  previewPollTimer = setInterval(pollPreviewStatus, 2500);
}

/* Stop the poll if running. */
function stopPreviewPolling(){ if(previewPollTimer){ clearInterval(previewPollTimer); previewPollTimer = null; } }

/* Check the status once after a browse render; if the server is still
 * warming, keep polling every 2.5 s. Called from load(). */
function checkPreviewStatus(){
  stopPreviewPolling();
  setPreviewsWarming(0);
  if(state.mode !== "browse" || !settings.folder_preview) return;
  pollPreviewStatus().then(() => { if(previewsWarming > 0) startPreviewPolling(); });
}
