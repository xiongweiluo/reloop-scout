// Streamlit's component messages carry decoded text. Camera frames stay in the browser.
const main = document.querySelector("main");
const video = document.querySelector("video");
const scan = document.querySelector("#scan");
const file = document.querySelector("#file");
const status = document.querySelector("[role=status]");
const hostOrigin = new URL(document.referrer || location.href).origin;
const reader = new ZXingBrowser.BrowserMultiFormatReader();
let generation = 0;
let active = false;
let stream = null;
let controls = null;
let timeout = null;

function send(type, fields) {
  window.parent.postMessage({isStreamlitMessage: true, type: "streamlit:" + type, ...fields}, hostOrigin);
}

function resize() {
  send("setFrameHeight", {height: Math.ceil(main.getBoundingClientRect().height)});
}

function stop() {
  generation++;
  active = false;
  clearTimeout(timeout);
  controls?.stop();
  controls = null;
  stream?.getTracks().forEach(track => track.stop());
  stream = null;
  video.srcObject = null;
  video.hidden = true;
  scan.textContent = "Scan label";
}

function finish(text, message) {
  stop();
  status.textContent = message;
  const id = crypto.getRandomValues(new Uint32Array(4)).join("-");
  send("setComponentValue", {dataType: "json", value: {id, text}});
}

scan.onclick = async () => {
  if (active) {
    stop();
    status.textContent = "Scan stopped. You can enter the printed article number.";
    return;
  }
  stop();
  const attempt = generation;
  if (!navigator.mediaDevices?.getUserMedia) {
    finish("", "Live camera unavailable. Read a label photo or enter the printed number.");
    return;
  }
  active = true;
  scan.textContent = "Stop scan";
  status.textContent = "Allow camera access, then point the rear camera at one QR code or barcode.";
  try {
    const media = await navigator.mediaDevices.getUserMedia({
      video: {facingMode: {ideal: "environment"}, width: {ideal: 1280}}, audio: false
    });
    if (attempt !== generation) {
      media.getTracks().forEach(track => track.stop());
      return;
    }
    stream = media;
    video.hidden = false;
    const session = await reader.decodeFromStream(media, video, (result) => {
      if (attempt === generation && result) finish(result.getText(), "Label read.");
    });
    if (attempt !== generation) {
      session.stop();
      return;
    }
    controls = session;
    timeout = setTimeout(() => finish("", "No code found. Try better light, read a photo, or enter the printed number."), 25000);
  } catch {
    if (attempt === generation) finish("", "Camera unavailable. Allow camera access, read a label photo, or enter the printed number.");
  }
};

document.querySelector("#photo").onclick = () => {
  stop();
  status.textContent = "";
  file.click();
};
file.onchange = async () => {
  const photo = file.files[0];
  if (!photo) return;
  file.value = "";
  const attempt = ++generation;
  const url = URL.createObjectURL(photo);
  status.textContent = "Reading label…";
  try {
    const result = await reader.decodeFromImageUrl(url);
    if (attempt === generation) finish(result.getText(), "Label read.");
  } catch {
    if (attempt === generation) finish("", "No readable code in this photo. Try a clear close-up or enter the printed number.");
  } finally {
    URL.revokeObjectURL(url);
  }
};

window.addEventListener("pagehide", stop);
document.addEventListener("visibilitychange", () => { if (document.hidden && active) scan.click(); });
new ResizeObserver(resize).observe(main);
window.addEventListener("message", event => {
  if (event.source === window.parent && event.origin === hostOrigin && event.data?.type === "streamlit:render") resize();
});
send("componentReady", {apiVersion: 1});
resize();
