import { setupClipScroll } from "./clip-scroll.js";

export function setupClips() {
  const gallery = document.getElementById("clips");
  const dialog = document.getElementById("clip-player");
  const title = document.getElementById("clip-title");
  const category = document.getElementById("clip-category");
  const player = dialog.querySelector("video");
  const error = dialog.querySelector(".home-clip-error");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  setupClipScroll(gallery, dialog, motion);

  // Use one muted preview at a time. The gallery starts with posters alone.
  const preview = document.createElement("video");
  preview.className = "home-clip-preview";
  preview.muted = true;
  preview.playsInline = true;
  preview.loop = true;
  preview.setAttribute("aria-hidden", "true");

  function stopPreview() {
    if (!preview.parentElement) return;
    preview.pause();
    preview.removeAttribute("src");
    preview.load();
    preview.remove();
  }

  const hover = window.matchMedia("(hover: hover) and (pointer: fine)");
  motion.addEventListener("change", stopPreview);

  for (const clip of gallery.querySelectorAll(".home-clip")) {
    if (clip.tabIndex < 0) {
      // Pointer users can play repeated tiles without moving focus to a duplicate.
      clip.addEventListener("mousedown", event => event.preventDefault());
    }
    clip.addEventListener("pointerenter", event => {
      if (!hover.matches || event.pointerType === "touch" || motion.matches ||
          navigator.connection?.saveData || dialog.open) return;
      stopPreview();
      preview.src = clip.href;
      clip.prepend(preview);
      preview.play().catch(() => {
        if (preview.parentElement === clip && !preview.seeking && preview.paused) stopPreview();
      });
    });
    clip.addEventListener("pointerleave", () => {
      if (preview.parentElement === clip) stopPreview();
    });
    clip.addEventListener("click", event => {
      if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      stopPreview();
      title.textContent = clip.querySelector("strong").textContent;
      category.textContent = clip.querySelector(".home-clip-category").textContent;
      player.poster = clip.querySelector("img").src;
      error.querySelector("a").href = clip.href;
      error.hidden = true;
      player.src = clip.href;
      dialog.showModal();
      player.play().catch(() => { /* Native controls allow playback if autoplay is refused. */ });
    });
  }

  dialog.querySelector("button").addEventListener("click", () => dialog.close());
  player.addEventListener("error", () => { error.hidden = false; });
  dialog.addEventListener("close", () => {
    player.pause();
    player.removeAttribute("src");
    player.load();
  });
}
