function onResize(nodes, fn) {
  if (typeof ResizeObserver !== "function") return null;
  const later = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (cb) => setTimeout(cb, 16);
  let frame = 0;
  const observer = new ResizeObserver(() => {
    if (frame) return;
    frame = later(() => {
      frame = 0;
      fn();
    });
  });
  for (const node of nodes) observer.observe(node);
  return observer;
}

const PIXELS_PER_SECOND = 16;
const MANUAL_PAUSE_MS = 1600;

function repeatTiles(tiles) {
  return tiles.map(tile => {
    const copy = tile.cloneNode(true);
    copy.setAttribute("aria-hidden", "true");
    copy.querySelector("a").tabIndex = -1;
    return copy;
  });
}

function setupLane(lane, direction) {
  const tiles = [...lane.children];
  const before = repeatTiles(tiles);
  const after = repeatTiles(tiles);
  lane.prepend(...before);
  lane.append(...after);

  let cycleWidth = 0;
  let position = 0;
  let lastWritten = lane.scrollLeft;
  let waitUntil = 0;
  let hovered = false;
  const pointers = new Set();

  function write() {
    lane.scrollLeft = position;
    lastWritten = lane.scrollLeft;
  }

  // All three sequences have the same width. Jumping by that width keeps the same
  // tiles in view and leaves room for native scrolling in either direction.
  function wrap() {
    position = cycleWidth + ((position % cycleWidth) + cycleWidth) % cycleWidth;
  }

  function measure() {
    const width = after[0].getBoundingClientRect().left - tiles[0].getBoundingClientRect().left;
    if (!width || width === cycleWidth) return;
    const phase = cycleWidth ? lane.scrollLeft / cycleWidth : 0;
    cycleWidth = width;
    position = phase * cycleWidth;
    wrap();
    write();
  }

  function hold() {
    waitUntil = performance.now() + MANUAL_PAUSE_MS;
  }

  lane.addEventListener("pointerenter", event => { hovered = event.pointerType === "mouse"; });
  lane.addEventListener("pointerleave", () => { hovered = false; });
  lane.addEventListener("wheel", hold, { passive: true });
  lane.addEventListener("pointerdown", event => {
    pointers.add(event.pointerId);
    hold();
  }, { passive: true });

  function release(event) {
    if (pointers.delete(event.pointerId)) hold();
  }
  window.addEventListener("pointerup", release);
  window.addEventListener("pointercancel", release);
  window.addEventListener("blur", () => {
    pointers.clear();
    hovered = false;
  });

  measure();
  onResize([lane], measure);

  return {
    lane,
    advance(now, elapsed) {
      const actual = lane.scrollLeft;
      if (actual !== lastWritten) {
        position = lastWritten = actual;
        hold();
      }
      if (!cycleWidth || hovered || pointers.size || now < waitUntil || lane.contains(document.activeElement)) return;

      position += direction * PIXELS_PER_SECOND * elapsed / 1000;
      if (position < cycleWidth || position >= cycleWidth * 2) wrap();
      write();
    },
  };
}

export function setupClipScroll(gallery, dialog, motion) {
  const lanes = [...gallery.querySelectorAll(".home-clip-lane")].map((lane, index) => setupLane(lane, index === 0 ? 1 : -1));
  const toggle = document.getElementById("clip-scroll-toggle");
  const visible = new Set();
  let paused = false;
  let frame = 0;
  let previousTime;

  function update() {
    if (paused || motion.matches || document.hidden || !visible.size) {
      cancelAnimationFrame(frame);
      frame = 0;
      previousTime = undefined;
    } else if (!frame) {
      frame = requestAnimationFrame(tick);
    }
  }

  function tick(now) {
    frame = 0;
    const elapsed = Math.min(now - (previousTime ?? now), 40);
    previousTime = now;
    if (!dialog.open) {
      for (const row of lanes) {
        if (visible.has(row.lane)) row.advance(now, elapsed);
      }
    }
    update();
  }

  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (entry.isIntersecting) visible.add(entry.target);
      else visible.delete(entry.target);
    }
    update();
  });
  for (const { lane } of lanes) observer.observe(lane);

  toggle.hidden = motion.matches;
  toggle.addEventListener("click", () => {
    paused = !paused;
    const label = paused ? "Resume scrolling" : "Pause scrolling";
    toggle.toggleAttribute("data-paused", paused);
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
    update();
  });
  motion.addEventListener("change", () => {
    toggle.hidden = motion.matches;
    update();
  });
  document.addEventListener("visibilitychange", update);
}
