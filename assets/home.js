import { setupClips } from "./clips.js";

const root = document.documentElement;
const themeButton = document.getElementById("theme-toggle");
const themeKey = "aubg-public-theme";
function applyTheme(theme) {
  root.dataset.theme = theme;
  if (!themeButton) return;
  const next = theme === "dark" ? "light" : "dark";
  const label = `Switch to ${next} theme`;
  themeButton.setAttribute("aria-label", label);
  themeButton.title = label;
}
let initialTheme = "dark";
try {
  if (localStorage.getItem(themeKey) === "light") initialTheme = "light";
} catch { /* Storage is optional. */ }
applyTheme(initialTheme);
themeButton?.addEventListener("click", () => {
  const theme = root.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(theme);
  try { localStorage.setItem(themeKey, theme); } catch { /* Storage is optional. */ }
});

function setupHeroWall() {
  const wall = document.querySelector(".home-hero-wall");
  const video = wall.querySelector("video");
  const compact = window.matchMedia("(max-width: 560px)");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const connection = navigator.connection;
  const wantsStill = () => reducedMotion.matches || Boolean(connection?.saveData);
  let onScreen = false;

  function updatePlayback() {
    const still = wantsStill();
    const source = compact.matches ? video.dataset.tall : video.dataset.wide;
    const loadedSource = video.getAttribute("src");
    if (loadedSource && (still || loadedSource !== source)) {
      wall.classList.remove("has-frame");
      video.removeAttribute("src");
      video.load();
    }
    if (still || !onScreen || document.hidden) {
      video.pause();
      return;
    }
    if (!video.hasAttribute("src")) video.src = source;
    if (video.paused) video.play().catch(() => { /* Keep the poster when autoplay is blocked. */ });
  }

  video.addEventListener("playing", () => {
    wall.classList.add("has-frame");
  });
  video.addEventListener("error", () => {
    wall.classList.remove("has-frame");
  });
  reducedMotion.addEventListener("change", updatePlayback);
  compact.addEventListener("change", updatePlayback);
  connection?.addEventListener("change", updatePlayback);
  document.addEventListener("visibilitychange", updatePlayback);

  new IntersectionObserver(([entry]) => {
    onScreen = entry.isIntersecting;
    updatePlayback();
  }).observe(wall);
}

setupHeroWall();
setupClips();

function setupAnimation() {
  const video = document.getElementById("hero-video");
  const caption = document.getElementById("hero-caption");
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  let visible = false;
  video.autoplay = false;

  function update() {
    if (!visible || document.hidden) {
      video.pause();
      return;
    }
    if (!video.hasAttribute("src")) video.src = video.dataset.source;
    if (motion.matches || navigator.connection?.saveData) {
      video.pause();
      video.controls = true;
    } else {
      video.play().catch(error => {
        if (error.name === "NotAllowedError") video.controls = true;
      });
    }
  }
  const sound = document.getElementById("hero-sound");
  function showSound() {
    const on = !video.muted;
    const label = on ? "Turn sound off" : "Turn sound on";
    sound.setAttribute("aria-pressed", String(on));
    sound.title = label;
    sound.querySelector(".film-sound-label").textContent = on ? "Sound off" : "Sound on";
  }
  sound?.addEventListener("click", () => {
    video.muted = !video.muted;
    if (!video.muted && video.paused && visible) {
      if (!video.hasAttribute("src")) video.src = video.dataset.source;
      video.play().catch(() => { /* The native controls stay available. */ });
    }
  });
  video.addEventListener("volumechange", () => { if (sound) showSound(); });
  video.addEventListener("error", () => {
    caption.textContent = video.dataset.unavailable;
    if (sound) sound.hidden = true;
  });
  motion.addEventListener("change", update);
  navigator.connection?.addEventListener("change", update);
  document.addEventListener("visibilitychange", update);
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    update();
  }).observe(video);
}
setupAnimation();
