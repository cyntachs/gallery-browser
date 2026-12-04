/* ===========================================================================
 * Program  : Gallery Browser — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * app.js — entry module (loaded from index.html as type="module", so it
 * runs after the DOM is parsed and all imports are evaluated).
 *
 * The only module that depends on everything else (the rest of the graph
 * flows one way — no cycles). It is responsible for:
 *   - registering the card click action (cards.js doesn't import the
 *     navigation/lightbox modules — see the note in cards.js)
 *   - wiring every DOM event: toolbar (search, sort, kind, direction,
 *     view switch, back/forward, root change), lightbox, settings panel
 *   - the keyboard shortcuts (Esc / ← / → / Alt+← / Alt+→) and the
 *     infinite-scroll observer (loadMore)
 *   - changing the root directory and the settings panel
 *   - boot: fetch /api/info + /api/config, then load the root folder
 * ========================================================================== */

import { qs, state, info, settings, api, statusEl, setInfo } from "./core.js";
import { setCardAction, renderGrid } from "./cards.js";
import { navigate, load, loadMore, setViewButtons,
         maybeScrollTop, renderCrumbs, goBack, goForward, clearHistory } from "./browse.js";
import { openLightbox, stepLightbox, closeLightbox } from "./lightbox.js";

/* ---------------- card click action ----------------
 * Folder → navigate into it; media → open the lightbox over the grid's
 * current visible list (so ←/→ there matches what's on screen). */
setCardAction((list, entry) => {
  if(entry.kind === "dir") navigate("/" + entry.rel);
  else openLightbox(list, entry);
});

/* ---------------- root directory ----------------
 * Prompt for a new root directory, persist it via POST /api/config, then
 * jump to the new root. The server rejects non-directories and invalid
 * JSON; on success the header button shows the (shortened) new path. */
async function changeRoot(){
  try{ setInfo(await api("/api/info")); }catch(err){}
  const currentRoot = (info.root_dir || "").replace(/\\/g, "/");   // show \-paths (Windows) as /
  const nextRoot = prompt("Root directory (the browser is locked to this folder):", currentRoot);
  if(nextRoot === null) return;
  try{
    const response = await api("/api/config", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({root_dir: nextRoot.trim()})
    });
    const rootChanged = info.root_dir !== response.root_dir;
    info.root_dir = response.root_dir;
    qs("#rootbtn").textContent = shortRoot(response.root_dir);
    clearHistory();      // old paths belong to the previous tree
    if(rootChanged) resetSearchFilter();   // a filter from the old tree must not silently apply to the new one
    navigate("");
  }catch(err){ alert("Could not change root: " + err.message); }
}

/* Shorten a path for the header button: keep the tail, ellipsize the rest. */
function shortRoot(path){
  path = (path||"").replace(/\/+$/,"");
  return path.length > 46 ? "…" + path.slice(-44) : (path || "root…");
}

/* ---------------- settings panel ----------------
 * The checkboxes are persisted to config.json on every change (saveSettings);
 * the panel just reflects and applies the current `settings` values. */

/* Open the panel with the current values checked. */
function openSettings(){
  qs("#set-scroll").checked = !!settings.preserve_scroll;
  qs("#set-path").checked = !!settings.full_path_header;
  qs("#set-fp").checked = !!settings.folder_preview;
  qs("#settings").hidden = false;
}
function closeSettings(){ qs("#settings").hidden = true; }

/* Persist the settings to /api/config; adopt whatever the server returns
 * as the merged truth. */
async function saveSettings(){
  try{
    const response = await api("/api/config", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({settings: {
        preserve_scroll: !!settings.preserve_scroll,
        full_path_header: !!settings.full_path_header,
        folder_preview: !!settings.folder_preview,
      }})
    });
    if(response && response.settings) Object.assign(settings, response.settings);
  }catch(err){
    alert("Could not save settings: " + err.message);
  }
}

/* ---------------- event wiring ----------------
 * All listeners attach here at startup (the module runs after the DOM is
 * parsed, like a deferred classic script did).

 * The rule for toolbar controls: Gallery mode is sorted/filtered
 * server-side, so most changes re-query the server (load()); Browse mode
 * is client-side, so they just re-render the current folder (renderGrid).
 */

/* Search box: 200 ms debounce while the user types. */
let searchDebounceTimer = null;

/* Clear the search filter everywhere it lives: state, the input box, and
 * any pending debounce timer. Used when the root changes — a filter that
 * matched in the old tree would otherwise silently hide entries in the
 * new one (and the pending timer would even re-arm it a moment later).
 * When rootChanged is true the state is reset; a plain Escape still goes
 * through the keydown handler below, which does the same thing. */
function resetSearchFilter(){
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = null;
  state.filter = "";
  qs("#search").value = "";
}

qs("#search").addEventListener("input", (event) => {
  state.filter = event.target.value.trim();
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => {
    if(state.mode === "gallery") load();
    else renderGrid();
  }, 200);
});

qs("#sort").addEventListener("change", (event) => {
  state.sort = event.target.value;
  if(state.mode === "gallery") load();
  else { renderGrid(); maybeScrollTop(); }
});

qs("#kindsel").addEventListener("change", (event) => {
  state.kind = event.target.value;
  if(state.mode === "gallery") load();
});

/* Sort direction toggle (↑/↓). */
qs("#dirbtn").addEventListener("click", () => {
  state.direction *= -1;
  qs("#dirbtn").textContent = state.direction === 1 ? "↑" : "↓";
  if(state.mode === "gallery") load();
  else { renderGrid(); maybeScrollTop(); }
});

/* View switch: Browse re-loads the current folder, Gallery loads the
 * first gallery page. (pushHistory() is intentionally NOT called here —
 * the history stack is browse-only, and entering Gallery must not disturb
 * the user's place in the folder tree; returning via Browse re-loads the
 * same folder. — see the history section in browse.js.) */
qs("#v-browse").addEventListener("click", () => navigate(state.path || ""));
qs("#v-gallery").addEventListener("click", () => {
  state.mode = "gallery";
  setViewButtons();
  load();
});

/* Back / forward (browse-only; browse.js guards gallery mode). */
qs("#backbtn").addEventListener("click", goBack);
qs("#fwdbtn").addEventListener("click", goForward);

qs("#rootbtn").addEventListener("click", changeRoot);

/* Lightbox controls. */
qs("#lbprev").addEventListener("click", () => stepLightbox(-1));
qs("#lbnext").addEventListener("click", () => stepLightbox(1));
qs("#lbclose").addEventListener("click", closeLightbox);
/* A click on the backdrop (the overlay itself or the media container)
 * closes the lightbox; clicks on the media/buttons bubble from their own
 * handlers and don't hit this. */
qs("#lb").addEventListener("click", (event) => { if(event.target === qs("#lb") || event.target === qs("#lbbody")) closeLightbox(); });

/* Settings panel: open/close, and persist each checkbox on change. */
qs("#settingsbtn").addEventListener("click", openSettings);
qs("#set-close").addEventListener("click", closeSettings);
qs("#settings").addEventListener("click", (event) => {
  if(event.target === qs("#settings")) closeSettings();
});
qs("#set-scroll").addEventListener("change", (event) => {
  settings.preserve_scroll = event.target.checked;
  saveSettings();
});
qs("#set-path").addEventListener("change", (event) => {
  settings.full_path_header = event.target.checked;
  saveSettings();
  if(state.mode === "browse") renderCrumbs();
});
qs("#set-fp").addEventListener("change", (event) => {
  settings.folder_preview = event.target.checked;
  saveSettings();
  if(state.mode === "browse") load();   /* re-render to show/hide previews */
});

/* ---------------- keyboard shortcuts ----------------
 *   settings panel open  → Esc closes it
 *   lightbox open        → Esc closes, ←/→ step
 *   otherwise            → Alt+←/→ back/forward, Esc clears the search
 */
document.addEventListener("keydown", (event) => {
  if(!qs("#settings").hidden){
    if(event.key === "Escape") closeSettings();
    return;
  }
  if(!qs("#lb").hidden){
    if(event.key === "Escape") closeLightbox();
    else if(event.key === "ArrowLeft") stepLightbox(-1);
    else if(event.key === "ArrowRight") stepLightbox(1);
  } else {
    if(event.altKey && event.key === "ArrowLeft"){ event.preventDefault(); goBack(); }
    else if(event.altKey && event.key === "ArrowRight"){ event.preventDefault(); goForward(); }
    else if(event.key === "Escape"){
      qs("#search").value = ""; state.filter = "";
      if(state.mode === "gallery") load(); else renderGrid();
    }
  }
});

/* Infinite scroll: when the sentinel near the bottom of the grid gets
 * close to the viewport, fetch the next gallery page (loadMore no-ops
 * outside gallery mode or when everything is loaded). */
const scrollObserver = new IntersectionObserver((intersections) => {
  if(intersections.some(intersection => intersection.isIntersecting)) loadMore();
}, {rootMargin:"900px"});
scrollObserver.observe(qs("#sentinel"));

/* ---------------- boot ----------------
 * Fetch the server info and the persisted settings (falling back to
 * defaults if the settings endpoint fails), set the root button, then
 * load the root folder. If /api/info itself fails the app can't work —
 * show the reason in the status bar and stop. */
(async function boot(){
  try{
    setInfo(await api("/api/info"));
    try {
      const config = await api("/api/config");
      if(config && config.settings) Object.assign(settings, config.settings);
    } catch(err){ /* settings stay at defaults */ }
  }catch(err){
    statusEl.textContent = "server error: " + err.message; return;
  }
  qs("#rootbtn").textContent = shortRoot(info.root_dir);
  navigate("");
})();
