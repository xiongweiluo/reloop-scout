(() => {
  if (document.documentElement.dataset.deskImageViewer) return;
  document.documentElement.dataset.deskImageViewer = "ready";

  document.addEventListener("click", event => {
    const opener = event.target.closest?.("button[data-desk-photo]");
    if (!opener || document.querySelector("dialog.desk-image-viewer[open]")) return;

    const dialog = document.createElement("dialog");
    dialog.className = "desk-image-viewer";
    dialog.setAttribute("aria-labelledby", "desk-image-title");
    const heading = document.createElement("h2");
    heading.id = "desk-image-title";
    heading.textContent = opener.dataset.label;
    const close = document.createElement("button");
    close.type = "button";
    close.setAttribute("aria-label", "Close image");
    close.autofocus = true;
    close.textContent = "×";
    const header = document.createElement("header");
    header.append(heading, close);
    const image = new Image();
    image.alt = opener.dataset.label;
    image.src = opener.dataset.deskPhoto;
    dialog.append(header, image);
    (opener.closest('[data-baseweb="popover"], [role="dialog"]') || document.body).append(dialog);

    close.addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", e => {
      if (e.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      if (e.clientX < rect.left || e.clientX >= rect.right ||
          e.clientY < rect.top || e.clientY >= rect.bottom) dialog.close();
    });
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (opener.isConnected) opener.focus({preventScroll: true});
    }, {once: true});
    dialog.showModal();
  });
})();
