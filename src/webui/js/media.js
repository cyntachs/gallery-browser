/* ===========================================================================
 * Program  : Gallery Browser (Tailwind edition) — web UI
 * Author   : cyntachs
 * Requires : modern browser (ES modules, fetch, async/await), served by
 *            the Gallery Browser server (Python 3.12+)
 * media.js — <video>/<audio> lifecycle.
 *
 * A <video> that is removed from the DOM (or even just hidden) can keep its
 * network stream and audio alive. To guarantee nothing keeps playing in the
 * background, every teardown goes through releaseMedia():
 *   pause → drop src → load()    (load() flushes the element's resources)
 *
 * Two consumers:
 *   stopLightboxMedia()   — lightbox: halt the lightbox video before
 *                     switching to another item or closing
 *   hover previews  — muted live preview of a video tile on mouseover, max
 *                     3 at once, killed on mouseout / grid re-render
 * ========================================================================== */

import { qs, fileUrl } from "./core.js";

/* Pause and drop the source of every media element under `scope`.
 * Each step is guarded so one half-destroyed element can't break the loop. */
function releaseMedia(scope){
  if(!scope) return;
  scope.querySelectorAll("video, audio").forEach(el => {
    try { el.pause(); } catch(e){}
    try { el.removeAttribute("src"); el.load(); } catch(e){}
  });
}

/* Stop the lightbox media (called before switching items and on close, so
 * the previous video can't keep playing or streaming). */
export function stopLightboxMedia(){ releaseMedia(qs("#lbbody")); }

/* ---------------- hover previews ----------------
 * startHoverVideo() plays a muted, looping preview of the actual video over
 * the tile's placeholder; stopHoverVideo() stops it on mouseout. At most 3
 * previews play at once — starting a 4th kills the oldest. If playback
 * fails (unsupported codec, autoplay policy, network), killVideo() removes
 * the element and the static placeholder simply shows instead.
 */

/* Hover videos currently playing, oldest first (killed first). */
const activeHoverVideos = [];

/* Fully stop one hover video and remove it from the DOM and the list. */
function killVideo(video){
  try { video.pause(); } catch(err){}
  try { video.removeAttribute("src"); video.load(); } catch(err){}
  video.remove();
  const index = activeHoverVideos.indexOf(video);
  if(index >= 0) activeHoverVideos.splice(index, 1);
}

/* Start a preview on a video tile (no-op if one is already running there). */
export function startHoverVideo(thumb, entry){
  if(thumb.querySelector("video")) return;
  while(activeHoverVideos.length >= 3) killVideo(activeHoverVideos[0]);
  const videoEl = document.createElement("video");
  videoEl.className = "absolute inset-0 h-full w-full bg-black object-contain";
  videoEl.muted = true; videoEl.loop = true; videoEl.playsInline = true;
  videoEl.setAttribute("playsinline","");  // some mobile browsers still want the attribute
  videoEl.src = fileUrl(entry.rel);
  // Don't stream the first preview from byte 0 (perf C4): for long files
  // the first preview frame can be slow, so once the metadata is known
  // jump to ~1.5 s before playing (the server answers Range requests
  // correctly — httpd.py _serve_file).
  videoEl.addEventListener("loadedmetadata", () => {
    try {
      if(isFinite(videoEl.duration) && videoEl.duration > 2) videoEl.currentTime = 1.5;
    } catch(err){}
  }, {once: true});
  thumb.appendChild(videoEl);
  activeHoverVideos.push(videoEl);
  const playPromise = videoEl.play();
  if(playPromise && playPromise.catch) playPromise.catch(() => killVideo(videoEl));
}

/* Stop the preview on one tile (mouseout). */
export function stopHoverVideo(thumb){
  const video = thumb.querySelector("video");
  if(video) killVideo(video);
}

/* Stop every hover preview (grid re-render, lightbox open/close). */
export function stopAllVideos(){
  while(activeHoverVideos.length) killVideo(activeHoverVideos[0]);
}
