/* ===========================================================================
 * Program  : Gallery Browser (Tailwind edition) — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * lightbox.js — full-size viewer.
 *
 * openLightbox(list, entry) shows entry of the given list (the grid's
 * current visible entries, passed in by the card click action). ←/→ (the
 * header buttons or the keyboard) step through the list with wrap-around;
 * Esc, ✕, or a click on the backdrop closes it.
 *
 * Media handling:
 *   image  → the full file
 *   video  → controls + autoplay, inline (no fullscreen hijacking)
 *   other  → an "no preview available" placeholder
 * Every switch and close calls stopLightboxMedia() (media.js), which pauses and
 * releases the previous <video> so nothing keeps playing or streaming in
 * the background.
 *
 * The caption under the media shows size, modified date and the relative
 * path (folders get no caption).
 * ========================================================================== */

import { qs, state, fileUrl, fmtSize, fmtDate } from "./core.js";
import { stopLightboxMedia, stopAllVideos } from "./media.js";

/* Show entry `entry` of `list`. The list + position are saved in state so
 * stepLightbox() and closeLightbox() can resume/restore from anywhere.
 *
 * The index is looked up through a per-list rel→index map (perf C1): the
 * old list.indexOf(entry) was O(n) over up to 100k entries on every open;
 * the map is built once per list and amortised over all the steps. */
const listIndexCache = new WeakMap();
function indexIn(list, entry){
  let map = listIndexCache.get(list);
  if(!map){
    map = new Map();
    list.forEach((item, i) => { if(!map.has(item.rel)) map.set(item.rel, i); });
    listIndexCache.set(list, map);
  }
  const index = map.get(entry.rel);
  return index === undefined ? -1 : index;
}

export function openLightbox(list, entry){
  state.lightbox_list = list;
  state.lightbox_index = indexIn(list, entry);
  if(state.lightbox_index < 0) state.lightbox_index = list.indexOf(entry);
  showLightbox();
}

/* Neighbor prefetch (perf C1): showLightbox() used to load the full
 * original on every step with no warm-up, so stepping through a photo set
 * re-downloaded everything. After showing item i, start new Image()
 * prefetches for i+1 and i−1 (images only — videos are streamed in place)
 * so the browser cache is warm before the next step. The old prefetches
 * are aborted (src = "") on every switch. */
let prefetchImgs = [];
function prefetchNeighbors(){
  for(const oldImg of prefetchImgs){
    try { oldImg.src = ""; } catch(err){}
  }
  prefetchImgs = [];
  const list = state.lightbox_list;
  if(!list || list.length < 2) return;
  const n = list.length;
  for(const delta of [1, -1]){
    const neighbor = list[(state.lightbox_index + delta + n) % n];
    if(neighbor && neighbor.kind === "image"){
      const im = new Image();
      im.src = fileUrl(neighbor.rel);
      prefetchImgs.push(im);
    }
  }
}

/* Render the current lightbox entry (releasing any previous media first). */
function showLightbox(){
  const list = state.lightbox_list;
  const entry = list[state.lightbox_index];
  const body = qs("#lbbody");
  stopLightboxMedia();          // stop any previous lightbox video/audio first
  body.innerHTML = "";
  stopAllVideos();              // and kill any tile hover previews
  if(entry.kind === "image"){
    const img = new Image(); img.alt = entry.name; img.src = fileUrl(entry.rel);
    img.className = "max-h-full max-w-full object-contain";
    body.appendChild(img);
  } else if(entry.kind === "video"){
    const videoEl = document.createElement("video");
    videoEl.src = fileUrl(entry.rel); videoEl.controls = true; videoEl.autoplay = true;
    videoEl.playsInline = true; videoEl.setAttribute("playsinline","");
    videoEl.className = "w-full max-h-full max-w-full";
    body.appendChild(videoEl);
  } else {
    // Built with createElement/textContent (never innerHTML): the filename
    // is user-controlled and could otherwise inject markup/script.
    const box = document.createElement("div");
    box.className = "flex flex-col items-center px-5 py-[60px] text-dim";
    const iconEl = document.createElement("div");
    iconEl.className = "mb-2.5 text-[40px]"; iconEl.textContent = "📄";
    const msg = document.createElement("div");
    msg.textContent = entry.name + " — no preview available";
    box.appendChild(iconEl);
    box.appendChild(msg);
    body.appendChild(box);
  }
  qs("#lbname").textContent = entry.name;
  qs("#lbidx").textContent = (state.lightbox_index + 1) + " / " + list.length;
  qs("#lbcap").textContent = entry.kind === "dir" ? ""
    : fmtSize(entry.size) + "  •  " + fmtDate(entry.mtime) + "  •  " + entry.rel;
  qs("#lb").hidden = false;
  document.body.style.overflow = "hidden";   // lock page scroll while open
  prefetchNeighbors();
}

/* Step by delta (±1) with wrap-around. */
export function stepLightbox(delta){
  if(!state.lightbox_list) return;
  state.lightbox_index = (state.lightbox_index + delta + state.lightbox_list.length) % state.lightbox_list.length;
  showLightbox();
}

/* Close: stop the media, restore page scrolling, clear the lightbox state. */
export function closeLightbox(){
  stopLightboxMedia();          // pause + drop src so it can't keep playing
  stopAllVideos();
  qs("#lb").hidden = true;
  document.body.style.overflow = "";
  state.lightbox_list = null; state.lightbox_index = -1;
}
