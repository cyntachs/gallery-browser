/* ===========================================================================
 * Program  : Gallery Browser — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * cards.js — grid rendering.
 *
 * Turns the current entries (visible() from core.js) into <figure> cards
 * inside #grid, and handles the empty state.
 *
 * Cards are display-only: what a click does (navigate into a folder, or
 * open the lightbox) is registered once by app.js via setCardAction().
 * That indirection exists because the modules implementing those actions
 * (browse.js, lightbox.js) import renderGrid() from this file — importing
 * them directly would create a circular dependency.
 *
 * Re-rendering is cheap by design (a profiling finding): the old code
 * did grid.innerHTML = "" and rebuilt EVERY card on every call — each
 * filter keystroke, each sort click, and, worst of all, every Gallery
 * page append (appendEntries → renderGrid), so scrolling a large gallery
 * was O(n²) DOM work that blocked the main thread (profiler: long
 * "renderGrid" frames, event processing delays). Now the grid is
 * reconciled against the cardMap registry below: existing cards are
 * moved into place (the browser reuses their layout; <img> elements are
 * NOT re-created, so no re-decode/re-fetch), missing ones are built, and
 * ones whose rel left state.entries are dropped. appendEntries() only
 * appends the new cards (pushed in place — no O(n) array copy per page,
 * perf C2).
 *
 * In-DOM window (perf C2): on large lists only the rows near the viewport
 * stay in the DOM; off-screen cards are parked in the cardMap registry
 * (off-DOM — the same mechanism already used for filtered-out cards) and
 * re-inserted on scroll. Grid rows have a uniform height (16:10 thumb +
 * single-line truncated caption), so the window is placed with explicit
 * grid rows/columns and two invisible spacers that hold the total scroll
 * height. Small lists render exactly as before.
 *
 * Card contents per kind (all generation happens in server-side background
 * tasks — /thumb and /preview answer 503 while the warm pass still works,
 * and each card swaps its temporary icon for the real image via a bounded
 * retry; see requestThumb()):
 *   dir     folder icon + the composite preview image (/preview) that
 *           fades in once it loads; while the server is still generating
 *           it, a pulsing ⏳ badge (animate-fpvpulse on the badge) shows;
 *           terminal states (empty / failed) settle via the preview-status
 *           poll (reprimeReady)
 *   image   a subtle 🖼 glyph → thumbnail at the configured tile width
 *   video   placeholder ▶ + optional poster frame at the configured tile
 *           width (404s silently when the server has no ffmpeg) +
 *           a duration pill (bottom-right, plain ▶ until the length is
 *           known — see the duration-fetch section below) + live hover
 *           preview (media.js)
 *   other   plain file icon (these only ever appear in the lightbox)
 *
 * First-viewport images get fetchpriority="high" (perf C5) so the initial
 * tiles fill before below-fold lazy tiles compete for connections.
 * ========================================================================== */

import { qs, state, thumbUrl, previewUrl, info, settings,
         fmtSize, fmtDate, fmtDuration, videoDuration, setDuration,
         visible, updateStatus, api,
         entryNameL, invalidateVisible } from "./core.js";
import { startHoverVideo, stopHoverVideo, stopAllVideos } from "./media.js";

/* Grid + empty-state elements (used by this module only). */
const grid = qs("#grid"), empty = qs("#empty");

/* ---------------- card click action ----------------
 * Registered by app.js as (list, entry) => void:
 *   entry is a folder → navigate into it
 *   entry is media    → open it in the lightbox (list = the grid's current
 *                       visible entries, so ←/→ there matches the grid)
 */
let cardAction = null;
export function setCardAction(fn){ cardAction = fn; }

/* ---------------- card registry (reconciliation) ----------------
 * rel → the <figure> built for that entry. It is the anchor that makes
 * renderGrid() a move/reuse pass instead of a full rebuild:
 *   - a card stays in the map (off-DOM) while its entry is still in
 *     state.entries, so unfiltering re-inserts the SAME node instead of
 *     rebuilding it (thumbnails already decoded, listeners already bound);
 *   - it is dropped (node + entry) once its rel leaves state.entries —
 *     a different folder was loaded, or the grid was reset;
 *   - appendEntries() only adds cards for the new rels;
 *   - in-DOM windowing (perf C2) parks off-screen cards here too.
 */
const cardMap = new Map();

/* Drop one card: out of the DOM (if there) and out of the registry. */
function dropCard(rel){
  const cardEl = cardMap.get(rel);
  if(!cardEl) return;
  cardEl.remove();
  cardMap.delete(rel);
}

/* The card for entry `entry` — the existing one if present, else a fresh one. */
function cardFor(entry){
  let card = cardMap.get(entry.rel);
  if(!card){ card = makeCard(entry); cardMap.set(entry.rel, card); }
  return card;
}

/* Drop every registry entry whose rel is no longer in state.entries — i.e.
 * cards belonging to a DIFFERENT folder (or the previous tree after a root
 * change). Cards of the current folder that are merely filtered out stay,
 * so unfiltering still reuses the same DOM nodes. This keeps the invariant
 * "cardMap only ever holds cards of the current entry list" true even on
 * paths that skip the normal reconciliation pass (renderGrid's empty-list
 * early return). */
function pruneForeignCards(){
  if(!cardMap.size) return;
  const entryRels = new Set(state.entries.map(entry => entry.rel));
  for(const rel of [...cardMap.keys()]){
    if(!entryRels.has(rel)) dropCard(rel);
  }
}

/* ---------------- card building ---------------- */

/* Tile image width: the server's configured thumb_width — the warm pass
 * generates exactly that width, so card requests are cache hits (perf H1:
 * grid cards are ~190–250 CSS px, and the configured width is sharp on
 * retina).  For w= requests the server downscales even *small* originals
 * (for a tile the pixel size, not the file size, is what matters).  The
 * lightbox keeps using the full file via fileUrl(). */
function tileWidth(){ return info.thumb_width || 480; }

/* How many of the first ~dozen visible images get fetchpriority="high"
 * (perf C5): the initial viewport fills before below-fold lazy tiles
 * compete for the browser's 6 connections per origin. */
const HIGH_PRIORITY_COUNT = 12;

/* ---------------- thumbnail readiness (background generation) ----------
 * /thumb and /preview never generate in the request thread anymore: a
 * cache miss is a 503 and the scan-driven warm pass fills the cache in
 * the background.  An <img> element cannot see the status code, so each
 * media card asks with fetch() instead:
 *   200 → assign the src (a cache hit: the server caches 200s for a year)
 *         and run onReady() (fade the image in, drop the temporary glyph);
 *   503 → retry with a bounded backoff (the warm pass lands the artifact
 *         shortly); stops when the card leaves the DOM or the cap is hit;
 *   404 → terminal (e.g. a video poster without ffmpeg) — keep the glyph.
 * Folder tiles use the server's preview-status poll instead (browse.js). */
const THUMB_RETRY_MS = 2000;     // first retry cadence while warming
const THUMB_RETRY_CAP_MS = 8000; // backoff ceiling — the warm pass can run
                                 // for minutes on a big library (single
                                 // thread, images wave first), so the retry
                                 // horizon must span it: ~9 min of attempts
                                 // before the glyph simply stays.
const THUMB_RETRY_MAX = 75;

/* Registry of media cards, keyed by their <img> element:
 *   thumbWanted — the card still wants its thumbnail to show once the warm
 *                 pass lands it (removed on success, on 404, on give-up);
 *   thumbActive — a retry chain is currently running for it.
 * A chain parked off-DOM (windowed grid recycles cards) stops on its next
 * tick but the card stays `wanted`; rearmPendingThumbs() restarts the chain
 * when the card re-enters the DOM and the artifact may be ready by now —
 * without it, scrolled-in cards kept their placeholder forever while the
 * same files showed fine after a gallery-mode resetGrid() rebuilt them. */
const thumbWanted = new WeakSet();
const thumbActive = new WeakSet();

function requestThumb(entry, imgEl, onReady, attempt = 0){
  thumbActive.add(imgEl);
  fetch(thumbUrl(entry.rel, tileWidth()))
    .then(response => {
      if(response.ok){
        thumbActive.delete(imgEl);
        thumbWanted.delete(imgEl);
        imgEl.onload = onReady;
        imgEl.src = thumbUrl(entry.rel, tileWidth());
        return;
      }
      if(response.status === 404){   // terminal — keep the glyph
        thumbActive.delete(imgEl);
        thumbWanted.delete(imgEl);
        return;
      }
      throw new Error("still warming");     // 503 (or anything else)
    })
    .catch(() => {
      if(attempt >= THUMB_RETRY_MAX){
        thumbActive.delete(imgEl);
        thumbWanted.delete(imgEl);   // gave up for good — the glyph stays
        return;
      }
      const cardEl = imgEl.closest("figure");
      if(cardEl && !cardEl.isConnected){
        // parked/recycled: stop the chain, keep `wanted` so re-entering
        // the DOM re-arms it (see rearmPendingThumbs)
        thumbActive.delete(imgEl);
        return;
      }
      const delay = Math.min(THUMB_RETRY_MS * 1.25 ** attempt,
                             THUMB_RETRY_CAP_MS);
      setTimeout(() => requestThumb(entry, imgEl, onReady, attempt + 1),
                 delay);
    });
}

/* Restart the thumbnail chain for every `cardEls` card that just (re-)
 * entered the DOM, still wants its thumbnail, has no live chain and has
 * not loaded yet. Called by the render paths right after they insert
 * cards, so both the scroll window and unfiltering recover parked cards. */
function rearmPendingThumbs(cardEls){
  for(const cardEl of cardEls){
    const imgEl = cardEl.querySelector("img[data-prio]");
    if(!imgEl) continue;
    if(!thumbWanted.has(imgEl)) continue;
    if(thumbActive.has(imgEl)) continue;
    if(imgEl.complete && imgEl.naturalWidth > 0) continue;
    if(typeof cardEl.__armThumb === "function") cardEl.__armThumb();
  }
}

/* The tooltip line for an entry: "folder" for dirs, else size + created,
 * plus the length for videos once it is known (refreshed in place by
 * applyDurations() when a batch fetch resolves it). */
function cardMeta(entry){
  if(entry.kind === "dir") return "folder";
  let meta = fmtSize(entry.size) + "  •  created " + fmtDate(entry.ctime || entry.mtime);
  if(entry.kind === "video"){
    const dur = videoDuration(entry);
    if(dur !== null) meta += "  •  length " + fmtDuration(dur);
  }
  return meta;
}

/* Build one <figure> card for entry `entry` (contents per kind are described
 * in the module header). The click is delegated to the registered action,
 * so this module never needs to know who implements navigation. */
export function makeCard(entry){
  const card = document.createElement("figure");
  card.className =
    "group block cursor-pointer overflow-hidden rounded-xl border border-line bg-panel"
    + " transition-all duration-150 hover:-translate-y-0.5 hover:border-[#3a4553]";
  card.title = entry.name + "  —  " + cardMeta(entry);
  card.__rel = entry.rel;     // visibility reporting (see visiblePreviewRels)
  card.__kind = entry.kind;

  const thumb = document.createElement("div");
  thumb.className =
    "relative flex aspect-[16/10] w-full items-center justify-center overflow-hidden"
    + " bg-gradient-to-br from-[#1c2430] to-[#0b0e12]";

  if(entry.kind === "dir"){
    // folder icon shows first; the composite preview fades in over it as
    // soon as it has loaded. While the warm pool is still generating
    // (/preview answers 503), the badge pulses (animate-fpvpulse) and the
    // status bar carries a "previews generating" note, so a fresh start
    // never looks frozen. Terminal states (empty / failed folders) settle
    // via the preview-status poll (reprimeReady).
    const folderIconEl = document.createElement("div");
    folderIconEl.className = "text-[42px] opacity-80"; folderIconEl.textContent = "🗀";
    thumb.appendChild(folderIconEl);
    if(settings.folder_preview){
      const previewWrapEl = document.createElement("div");
      previewWrapEl.className = "absolute inset-0 opacity-0 transition-opacity duration-300";
      previewWrapEl.setAttribute("data-fpv", "");   // hook for the preview-poll retry
      const badge = document.createElement("div");
      badge.className = "pointer-events-none absolute bottom-2 right-2 z-[2]"
        + " flex h-[26px] w-[26px] items-center justify-center rounded-full"
        + " bg-black/55 text-[13px] opacity-0";
      badge.setAttribute("data-fpvbadge", "");   // hook for the poll retry
      badge.textContent = "📁";
      const previewImgEl = new Image();
      previewImgEl.loading = "lazy"; previewImgEl.decoding = "async"; previewImgEl.alt = "";
      previewImgEl.setAttribute("data-prio", "");   // fetchpriority target (see above)
      previewImgEl.src = previewUrl(entry.rel);
      previewImgEl.onload = () => {
        // Undo the hide onerror applied to a 503'd first request: without
        // this, a preview that failed once (composite still generating) and
        // succeeded on a reprimedPreviews()/reprimeReady() retry would load
        // into a display:none <img> — the wrapper fades in around nothing
        // and the tile keeps its folder icon forever (polling has stopped by
        // then, so nothing ever recovers it). No-op for tiles whose first
        // request succeeded.
        previewImgEl.classList.remove("hidden");
        previewWrapEl.classList.add("opacity-100");   // fade the composite in
        badge.classList.remove("opacity-0", "animate-fpvpulse");
        // onerror had swapped the glyph to ⏳; put the folder chip back so a
        // retry that succeeds looks exactly like a first-try success
        badge.textContent = "📁";
      };
      previewImgEl.onerror = () => {            // still generating (503):
        if(previewWrapEl.dataset.fpfailed === "1") return;  // settled as failed — stay put
        previewImgEl.className = "hidden";      // hide the broken <img>,
        badge.textContent = "⏳";               // show a pulsing badge
        badge.classList.remove("opacity-0");
        badge.classList.add("animate-fpvpulse");
      };
      previewWrapEl.appendChild(previewImgEl);
      thumb.appendChild(previewWrapEl);
      thumb.appendChild(badge);          // sibling of previewWrapEl, so the badge
      // is not caught by previewWrapEl's fade-in opacity
    }
  } else if(entry.kind === "image"){
    // temporary icon: a subtle picture glyph shows while the warm pass is
    // still generating the real thumbnail (/thumb answers 503); it is
    // replaced by a fade-in as soon as the thumbnail loads.
    const glyphEl = document.createElement("div");
    glyphEl.className = "relative pointer-events-none text-[44px] opacity-[.45]";
    glyphEl.textContent = "🖼";
    thumb.appendChild(glyphEl);
    const img = new Image();
    // relative: paints above the glyph (DOM order)
    img.className = "relative block h-full w-full object-contain"
      + " opacity-0 transition-opacity duration-300";
    img.loading = "lazy"; img.decoding = "async"; img.alt = entry.name;
    img.setAttribute("data-prio", "");   // fetchpriority target (see above)
    thumb.appendChild(img);
    const onThumbReady = () => {
      img.classList.remove("opacity-0");
      img.classList.add("opacity-100");
      glyphEl.remove();
    };
    thumbWanted.add(img);
    card.__armThumb = () => requestThumb(entry, img, onThumbReady);
    requestThumb(entry, img, onThumbReady);
  } else if(entry.kind === "video"){
    // placeholder (always visible when no poster is available)
    const placeholderEl = document.createElement("div");
    placeholderEl.className = "relative pointer-events-none text-[44px] opacity-[.45]"; placeholderEl.textContent = "▶";
    thumb.appendChild(placeholderEl);
    // poster frame (503s while the warm pass still generates it; 404s
    // silently when the server has no ffmpeg — the ▶ then simply stays)
    const img = new Image();
    img.className = "relative block h-full w-full object-contain"
      + " opacity-0 transition-opacity duration-300";
    img.loading = "lazy"; img.alt = "";
    img.setAttribute("data-prio", "");   // fetchpriority target (see above)
    thumb.appendChild(img);
    const onPosterReady = () => {
      img.classList.remove("opacity-0");
      img.classList.add("opacity-100");
      placeholderEl.remove();   // no longer needed once a frame shows
    };
    thumbWanted.add(img);
    card.__armThumb = () => requestThumb(entry, img, onPosterReady);
    requestThumb(entry, img, onPosterReady);
    // duration pill (bottom-right): the video's length once known
    // ("3:45" / "1:02:03"), the plain ▶ glyph until then. Auto-width —
    // the fixed square would clip longer durations.
    const badge = document.createElement("div");
    badge.className = "pointer-events-none absolute bottom-2 right-2"
    + " flex h-7 items-center justify-center rounded-full bg-black/55"
    + " px-2 text-xs text-white";
    badge.setAttribute("data-durbadge", "");   // hook for applyDurations()
    const dur = videoDuration(entry);
    badge.textContent = dur !== null ? fmtDuration(dur) : "▶";
    thumb.appendChild(badge);
    // live preview on hover (media.js stops it on mouseout)
    thumb.addEventListener("mouseenter", () => startHoverVideo(thumb, entry));
    thumb.addEventListener("mouseleave", () => stopHoverVideo(thumb));
  } else {
    thumb.innerHTML = '<div class="text-[42px] opacity-80">📄</div>';
  }

  const captionEl = document.createElement("figcaption");
  captionEl.className = "truncate px-2.5 py-[7px] text-[12.5px] text-dim group-hover:text-mist";
  captionEl.textContent = entry.name;
  card.appendChild(thumb); card.appendChild(captionEl);
  card.addEventListener("click", () => {
    if(cardAction) cardAction(visible(), entry);
  });
  return card;
}

/* ---------------- video duration fetch ----------------
 * The server embeds `dur` on entries whose length is already in its
 * durations DB; the rest is probed on demand. After every render/append —
 * and, while windowed, whenever scrolling brings new cards into view —
 * the rendered videos the client doesn't know yet are posted to
 * /api/durations (chunked to the server's batch cap, deduped against
 * in-flight requests and against this load's unresolvable set). The
 * answers fill the durations store (core.js) and the affected cards'
 * pills + tooltips in place; while the grid is sorted by duration the
 * store change invalidates the visible() memo, so one renderGrid
 * re-sorts. Durations are decorative: a failed batch never breaks the
 * grid — the pills simply keep their ▶. */
const DUR_BATCH = 200;              // ≤ the server's per-request cap
const durInFlight = new Set();      // rels a POST is currently resolving
const durFailed = new Set();        // rels unresolved this load (no retry storm)

/* Queue the durations of `entries`' videos: skip known lengths, in-flight
 * rels and this load's unresolvable set; post the rest in batches. */
function queueDurationFetch(entries){
  const want = [];
  for(const entry of entries){
    if(entry.kind !== "video") continue;
    if(videoDuration(entry) !== null) continue;
    if(durInFlight.has(entry.rel) || durFailed.has(entry.rel)) continue;
    want.push(entry.rel);
    durInFlight.add(entry.rel);
  }
  for(let i = 0; i < want.length; i += DUR_BATCH){
    postDurations(want.slice(i, i + DUR_BATCH));
  }
}

/* One batch POST: record every resolved length, mark the unresolved ones
 * (probe failed / no ffprobe / network error) so scrolling doesn't re-post
 * them on every frame, then push the new lengths into the UI. */
async function postDurations(rels){
  let found = null;
  try{
    const response = await api("/api/durations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items: rels }),
    });
    found = (response && response.durations) || {};
  }catch(err){
    // network/server failure — treated like "unresolvable" for this load
  }
  let changed = false;
  for(const rel of rels){
    const seconds = found ? found[rel] : undefined;
    if(typeof seconds === "number" && seconds > 0){
      setDuration(rel, seconds);
      changed = true;
    } else {
      durFailed.add(rel);
    }
  }
  for(const rel of rels) durInFlight.delete(rel);
  if(changed) applyDurations();
}

/* Push freshly resolved lengths into the UI: every registered video
 * card's pill + tooltip (the cardMap walk is DOM-independent, so parked
 * off-DOM cards settle too), then — only when the grid is sorted by
 * duration — one re-sorting render (setDuration already bumped the
 * durVersion carried by the visible() memo key). */
function applyDurations(){
  let resorted = false;
  for(const entry of state.entries){
    const dur = videoDuration(entry);
    if(dur === null) continue;
    const cardEl = cardMap.get(entry.rel);
    if(!cardEl) continue;
    const badge = cardEl.querySelector("[data-durbadge]");
    const text = fmtDuration(dur);
    if(badge && badge.textContent !== text) badge.textContent = text;
    cardEl.title = entry.name + "  —  " + cardMeta(entry);
    if(state.sort === "duration") resorted = true;
  }
  if(resorted) renderGrid();
}

/* ---------------- grid rendering ---------------- */

/* Clear the grid and refresh the status line. browse.js calls this at the
 * start of a gallery load so the previous page doesn't sit there while
 * the fetch is in flight. */
export function resetGrid(){
  stopAllVideos();              // the grid (and its hover previews) is going
  exitVirtual();                // drop spacers + the pinned row height
  grid.innerHTML = "";
  cardMap.clear();
  durFailed.clear();            // a fresh load retries unresolved lengths
  updateStatus();
}

/* Lay out #grid to match the current entries (visible()): existing cards
 * are moved into place, missing ones are built, cards whose rel left
 * state.entries are dropped. Swaps in the empty state when there is
 * nothing to show, and refreshes the status line. */
export function renderGrid(){
  stopAllVideos();              // drop any hover previews from the old grid
  const list = visible();
  if(!list.length){
    exitVirtual();
    grid.innerHTML = "";        // cardMap keeps (off-DOM) cards for unfiltering
    pruneForeignCards();        // ...but never cards of some OTHER folder
    empty.hidden = false;
    qs("#emptytext").textContent = state.filter
      ? "No items match “" + state.filter + "”."
      : (state.mode === "gallery"
          ? "No media files found under the root."
          : "This folder is empty.");
    updateStatus();
    return;
  }
  empty.hidden = true;
  const visibleRels = new Set(list.map(entry => entry.rel));
  const entryRels = new Set(state.entries.map(entry => entry.rel));
  for(const rel of [...cardMap.keys()]){
    if(!visibleRels.has(rel)){
      if(entryRels.has(rel)) cardMap.get(rel).remove();  // filtered out — keep for unfiltering
      else dropCard(rel);                                 // rel left the entry list
    }
  }
  const frag = document.createDocumentFragment();
  const placedCards = [];
  for(const entry of list){ const cardEl = cardFor(entry); placedCards.push(cardEl); frag.appendChild(cardEl); }
  grid.appendChild(frag);
  if(list.length >= VIRTUALIZE_MIN){
    // large list: keep only the rows near the viewport in the DOM
    if(enterVirtual(list)) renderWindow(list);   // queues the window's durations
    // measurement failed → the full render above stays, un-windowed:
    // every card is on screen, so queue them all (and re-arm thumbnails)
    else { rearmPendingThumbs(placedCards); queueDurationFetch(list); }
  } else {
    exitVirtual();
    // fetchpriority="high" for the first ~dozen images (perf C5)
    let highCount = 0;
    for(const child of grid.children){
      if(highCount >= HIGH_PRIORITY_COUNT) break;
      if(child.tagName !== "FIGURE") continue;
      const imgEl = child.querySelector("img[data-prio]");
      if(imgEl){ imgEl.setAttribute("fetchpriority", "high"); highCount++; }
    }
    rearmPendingThumbs(placedCards);   // unfiltered-in parked cards retry too
    queueDurationFetch(list);
  }
  updateStatus();
}

/* ---------------- in-DOM window (perf C2) ----------------
 * All cards used to stay in the DOM forever: a 100k-entry library →
 * 100k <figure>s, and memory + layout cost grew with library size even
 * though off-screen images are lazy. Now, on large lists, only the rows
 * within the viewport ± WINDOW_MARGIN_ROWS stay in the DOM; the rest are
 * parked in the cardMap registry (off-DOM, same as filtered-out cards)
 * and re-inserted on scroll.
 *
 * Grid rows are uniform (aspect-[16/10] thumb + single-line truncated
 * caption), so windowing uses explicit grid-row/grid-column placement
 * plus two invisible spacers (grid-column 1/-1, spanning the off-window
 * rows) that hold the total scroll height — the infinite-scroll sentinel
 * below the grid therefore still sits at the end of the WHOLE list.
 * While virtualized the grid's grid-auto-rows is pinned to the measured
 * card height, so the empty rows have the same height as the rendered
 * ones. Lists below VIRTUALIZE_MIN render fully, exactly as before.
 */
const VIRTUALIZE_MIN = 60;
const WINDOW_MARGIN_ROWS = 4;
let virtual = null;   // {cols, rowH, gap, total, totalRows, top, bottom}

/* One invisible row-spanner; placed per renderWindow() as needed. */
function createSpacer(){
  const spacerEl = document.createElement("div");
  spacerEl.style.gridColumn = "1 / -1";
  spacerEl.setAttribute("aria-hidden", "true");
  return spacerEl;
}

/* Measure the grid (column count, card height, row gap) and start
 * windowing `list`. Returns false when the geometry can't be measured —
 * the caller then keeps the full (un-windowed) render. */
function enterVirtual(list){
  if(!virtual){
    const styles = getComputedStyle(grid);
    const cols = (styles.gridTemplateColumns || "").split(/\s+/).filter(Boolean).length;
    let cardEl = grid.querySelector("figure");
    if(!cardEl){
      // no card in the grid yet: borrow one from the registry to measure
      const first = cardMap.values().next();
      if(!first.done){ grid.appendChild(first.value); cardEl = first.value; }
    }
    if(!cols || !cardEl) return false;
    const rowH = cardEl.getBoundingClientRect().height;
    if(!rowH || !isFinite(rowH) || rowH <= 0) return false;
    virtual = {
      cols, rowH,
      gap: parseFloat(styles.rowGap) || 0,
      total: list.length,
      totalRows: Math.ceil(list.length / cols),
      top: createSpacer(), bottom: createSpacer(),
    };
    // rows are uniform → pin them so the spacers can hold the full height
    grid.style.gridAutoRows = rowH + "px";
  } else {
    virtual.total = list.length;
    virtual.totalRows = Math.ceil(virtual.total / virtual.cols);
  }
  return true;
}

/* Leave windowing mode: spacers out, pinned row height off, explicit
 * placement cleared from every registered card (it would be wrong once
 * the grid flows normally again). */
function exitVirtual(){
  if(!virtual) return;
  virtual.top.remove();
  virtual.bottom.remove();
  virtual = null;
  grid.style.gridAutoRows = "";
  for(const cardEl of cardMap.values()){
    cardEl.style.gridRowStart = "";
    cardEl.style.gridColumnStart = "";
    cardEl.__vindex = undefined;
  }
}

/* (Re)place the in-DOM window for `list` (the current visible() list):
 * every card outside the viewport ±margin is parked off-DOM, every card
 * inside it is placed at its explicit row/column (an expando property
 * __vindex remembers which list index a card holds, so stale placements
 * from an older list are replaced, never trusted). */
function renderWindow(list){
  const v = virtual;
  if(!v) return;
  const stride = v.rowH + v.gap;
  const gridTop = grid.getBoundingClientRect().top + window.scrollY;
  const rel = window.scrollY - gridTop;
  let firstRow = Math.floor(rel / stride) - WINDOW_MARGIN_ROWS;
  let lastRow = Math.ceil((rel + window.innerHeight) / stride) + WINDOW_MARGIN_ROWS;
  firstRow = Math.max(0, firstRow);
  lastRow = Math.min(v.totalRows, lastRow);
  const startIdx = firstRow * v.cols;
  const endIdx = Math.min(v.total, lastRow * v.cols);

  // park every figure outside the window (and any card the current window
  // doesn't cover, e.g. leftover from a previously longer list)
  for(const child of [...grid.children]){
    if(child === v.top || child === v.bottom || child.tagName !== "FIGURE") continue;
    const idx = child.__vindex;
    if(idx === undefined || idx < startIdx || idx >= endIdx){
      // H4: a parked card's hover video must not keep streaming while
      // detached from the DOM — stopHoverVideo pauses it, drops its src
      // and unregisters it from activeHoverVideos (the renderGrid /
      // resetGrid paths already call stopAllVideos for the whole grid).
      stopHoverVideo(child);
      child.remove();
    }
  }

  // place the window's cards (explicit row + column: the grid fills each
  // row left → right in list order, no dependence on auto-placement)
  const frag = document.createDocumentFragment();
  const placedCards = [];
  let highCount = 0;
  for(let idx = startIdx; idx < endIdx; idx++){
    const entry = list[idx];
    if(!entry) continue;
    const cardEl = cardFor(entry);
    cardEl.__vindex = idx;
    cardEl.style.gridRowStart = String(Math.floor(idx / v.cols) + 1);
    cardEl.style.gridColumnStart = String((idx % v.cols) + 1);
    frag.appendChild(cardEl);
    placedCards.push(cardEl);
    if(highCount < HIGH_PRIORITY_COUNT){
      const imgEl = cardEl.querySelector("img[data-prio]");
      if(imgEl){ imgEl.setAttribute("fetchpriority", "high"); highCount++; }
    }
  }
  grid.appendChild(frag);
  // cards that scroll back into view get their thumbnail chain restarted
  // (a chain parked off-DOM stops on its next tick; see rearmPendingThumbs)
  rearmPendingThumbs(placedCards);

  // the spacers hold the rows outside the window (the pinned
  // grid-auto-rows gives every empty row the full card height)
  if(firstRow > 0){
    v.top.style.gridRowStart = "1";
    v.top.style.gridRowEnd = "span " + firstRow;
    if(v.top.parentElement !== grid) grid.appendChild(v.top);
  } else {
    v.top.remove();
  }
  const bottomRows = v.totalRows - lastRow;
  if(bottomRows > 0){
    v.bottom.style.gridRowStart = String(lastRow + 1);
    v.bottom.style.gridRowEnd = "span " + bottomRows;
    if(v.bottom.parentElement !== grid) grid.appendChild(v.bottom);
  } else {
    v.bottom.remove();
  }

  // the cards just placed are the ones the user can see: queue their
  // durations (scrolling deeper fetches the next window's — dedupe makes
  // the per-scroll call cheap)
  queueDurationFetch(list.slice(startIdx, endIdx));
}

/* Re-window on scroll (rAF-throttled) and on resize (debounced — the
 * column count and the card height can both change). */
let scrollRaf = 0;
function onScroll(){
  if(!virtual || scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = 0;
    if(virtual) renderWindow(visible());
  });
}
window.addEventListener("scroll", onScroll, {passive: true});
let resizeTimer = 0;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    if(!virtual) return;
    exitVirtual();      // the pinned geometry is stale — renderGrid re-measures
    renderGrid();
  }, 150);
});

/* Append cards for new entries (gallery pagination) — dedupe by path.
 * Only the NEW cards are added; the existing grid (and its already-loaded
 * thumbnails) is left intact. (The old full re-render here rebuilt every
 * card on every page, making a gallery scroll O(n²) DOM work.) */
export function appendEntries(newOnes){
  const existing = new Set(state.entries.map(entry => entry.rel));
  const fresh = newOnes.filter(entry => !existing.has(entry.rel));
  if(!fresh.length) return;
  // Push into the EXISTING array (perf C2): the old concat() copied the
  // whole ever-growing array per page — O(n²) overall. The visible() memo
  // keys on array identity, so invalidate it explicitly.
  state.entries.push(...fresh);
  invalidateVisible();
  const filterLower = state.filter.toLowerCase();
  const list = visible();
  empty.hidden = true;
  if(virtual){
    virtual.total = list.length;
    virtual.totalRows = Math.ceil(virtual.total / virtual.cols);
    renderWindow(list);
  } else {
    const frag = document.createDocumentFragment();
    let added = 0;
    for(const entry of fresh){
      if(filterLower && !entryNameL(entry).includes(filterLower)) continue;  // matches visible()
      frag.appendChild(cardFor(entry));
      added++;
    }
    if(added) grid.appendChild(frag);
    // the list just crossed the threshold → start windowing from here on
    if(list.length >= VIRTUALIZE_MIN && enterVirtual(list)) renderWindow(list);
    else if(!virtual){
      // fetchpriority="high" for the first ~dozen new images (perf C5)
      let highCount = 0;
      for(const child of [...grid.children].reverse()){
        if(highCount >= HIGH_PRIORITY_COUNT) break;
        if(child.tagName !== "FIGURE") continue;
        const imgEl = child.querySelector("img[data-prio]");
        if(imgEl){ imgEl.setAttribute("fetchpriority", "high"); highCount++; }
      }
      // the new cards are on screen: queue their durations (the windowed
      // branch above queues via renderWindow instead — new pages sit at
      // the bottom, outside the current window, until scrolled to)
      queueDurationFetch(fresh);
    }
  }
  updateStatus();
}

/* The rels of the folder tiles currently in the DOM (the scroll window).
 * browse.js rides them along with the preview-status poll (`vis=`) so the
 * server can queue the visible composites with priority. Cheap: the grid
 * holds at most the window plus a margin of cards. */
export function visiblePreviewRels(){
  const rels = [];
  for(const child of grid.children){
    if(child.tagName !== "FIGURE") continue;
    if(child.__kind === "dir" && child.__rel) rels.push(child.__rel);
  }
  return rels;
}

/* Re-request the folder previews that errored while the server was still
 * generating them (the pulsing ⏳ badge state): with cards (and their
 * <img> elements) now reused, an errored image won't reload by itself, so the
 * src assignment below retries it — by the time this runs the composites
 * are cached, so the retry loads instantly. Ready or in-flight previews
 * are left alone. (Works on parked off-DOM cards too: setting <img>.src
 * fetches regardless of DOM position.) */
export function reprimedPreviews(){
  for(const [rel, card] of cardMap){
    const previewWrapEl = card.querySelector("[data-fpv]");
    if(!previewWrapEl || previewWrapEl.dataset.fpfailed === "1") continue;
    const badge = card.querySelector("[data-fpvbadge]");
    if(!badge || !badge.classList.contains("animate-fpvpulse")) continue;
    const previewImgEl = previewWrapEl.querySelector("img");
    if(!previewImgEl) continue;
    badge.classList.remove("animate-fpvpulse");
    previewImgEl.src = previewUrl(rel);   // re-assign src → refetch (cache hit)
  }
}

/* Re-request ONLY the pending previews whose own composite is now ready.
 * `folders` is the per-sub-folder status map from /api/preview-status
 * ({name: "ready"|"warming"|"failed"|"none"}). Unlike reprimedPreviews()
 * above (which retries every pending tile and is used as a one-time
 * catch-up), this is called on every poll tick so a folder preview fades
 * in as soon as *its own* composite finishes — the page never waits for
 * every folder on it to be done before showing a single preview.
 * Tiles whose folder is still "warming" keep their pulsing ⏳ badge; they
 * are retried on a later tick once the server reports them "ready", so no
 * extra 503 is fired for a not-yet-built composite. Tiles whose folder is
 * "failed" (e.g. a video-only folder with no ffmpeg) are settled: the
 * badge stops pulsing and is hidden, and the tile keeps its folder icon
 * instead of pulsing ⏳ forever. The settled state is flagged on the
 * preview wrap element (data-fpfailed) so a late img error can't re-pulse the tile
 * after the server already reported the folder failed.
 *
 * `parentPath` is the rel path of the folder currently being viewed
 * ("" = root), supplied by browse.js from state.path. folders{} is keyed
 * by folder BASE NAME, which is unambiguous only while cardMap holds the
 * current folder's direct children; the parent check below enforces that
 * explicitly, so a stray card that somehow survives from another folder
 * (e.g. the early-return path in renderGrid when the list is empty) can
 * never be settled by a same-named sub-folder of the current view.
 */
export function reprimeReady(folders, parentPath){
  if(!folders) return;
  const prefix = (parentPath || "") ? parentPath + "/" : "";  // "" = root view
  for(const [rel, card] of cardMap){
    if(rel.slice(0, -rel.split("/").pop().length) !== prefix) continue;  // not a child of the viewed folder — leave untouched
    const previewWrapEl = card.querySelector("[data-fpv]");
    if(!previewWrapEl) continue;
    const badge = card.querySelector("[data-fpvbadge]");
    if(!badge) continue;
    const folderName = rel.split("/").pop();      // folders{} is keyed by base name
    if(folders[folderName] === "failed" || folders[folderName] === "none"){
      // terminal state — settle the tile (even if the ⏳ badge hasn't
      // started pulsing yet, i.e. the 404 is still in flight):
      previewWrapEl.dataset.fpfailed = "1";  // block onerror from re-pulsing
      badge.classList.remove("animate-fpvpulse");
      badge.classList.add("opacity-0");
      badge.textContent = "📁";              // back to the plain folder glyph
      const im = previewWrapEl.querySelector("img");
      if(im) im.classList.add("hidden");
      continue;
    }
    if(previewWrapEl.dataset.fpfailed === "1") continue;
    if(!badge.classList.contains("animate-fpvpulse")) continue;
    if(folders[folderName] !== "ready") continue;
    const previewImgEl = previewWrapEl.querySelector("img");
    if(!previewImgEl) continue;
    badge.classList.remove("animate-fpvpulse");
    previewImgEl.src = previewUrl(rel);   // re-assign src → refetch (now a cache hit)
  }
}
