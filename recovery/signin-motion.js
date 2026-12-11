// Align the catalogue result with the scan, including after a manual pause.
(() => {
  const scene = document.querySelector(".signin-art");
  if (!scene || scene.dataset.initialized) return;
  scene.dataset.initialized = "true";
  const film = scene.querySelector("video");
  const control = scene.querySelector(".scan-control");
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");

  function update() {
    const playing = !film.paused;
    scene.classList.toggle("scan-playing", playing);
    control.setAttribute("aria-label", playing ? "Pause scanning animation" : "Play scanning animation");
  }

  function play() {
    film.muted = true;
    film.play().catch(update); // Autoplay can require a tap on mobile.
  }

  function applyPreference() {
    syncScene();
    if (reduced.matches) {
      film.pause();
      control.hidden = true;
    } else if (!film.error) {
      control.hidden = false;
      if (!film.hasAttribute("src")) film.src = film.dataset.clip;
      play();
    }
  }

  // Cue boundaries follow the film, including seeks and the cut back to the delivery.
  const caption = scene.querySelector(".scan-caption");
  const phases = [
    {start: 0, label: "Furniture drop-off"},
    {start: 4.65, label: "Scan the furniture label"},
    {start: 8.32, label: "Match product", card: true},
    {start: 10.79, label: "Check the shelf against the catalogue"},
    {start: 12.42, label: "Return the scanner"},
    {start: 14.28, label: "Ready for the next item"},
    {start: 17.55, label: "Furniture drop-off"},
  ];
  const review = phases[2];
  function syncScene() {
    const phase = reduced.matches || film.error ? review
      : phases.reduce((last, next) => next.start <= film.currentTime ? next : last, phases[0]);
    if (caption.textContent !== phase.label) caption.textContent = phase.label;
    scene.classList.toggle("show-match", Boolean(phase.card));
  }
  if (typeof VTTCue === "function") {
    const track = film.addTextTrack("metadata");
    track.mode = "hidden";
    phases.forEach((phase, index) => {
      track.addCue(new VTTCue(phase.start, phases[index + 1]?.start ?? 19.2, phase.label));
    });
    track.addEventListener("cuechange", syncScene);
  } else {
    film.addEventListener("timeupdate", syncScene);
  }
  film.addEventListener("seeked", syncScene);
  film.addEventListener("playing", () => {
    scene.classList.add("film-ready");
    update();
  });
  film.addEventListener("pause", update);
  film.addEventListener("error", () => {
    scene.classList.add("scan-still");
    syncScene();
    control.hidden = true;
  });
  control.addEventListener("click", () => film.paused ? play() : film.pause());
  reduced.addEventListener("change", applyPreference);
  const observer = new MutationObserver(() => {
    if (scene.isConnected) return;
    reduced.removeEventListener("change", applyPreference);
    observer.disconnect();
  });
  observer.observe(document.body, {childList: true, subtree: true});
  applyPreference();
})();
