import { createScanner, readImage, releaseCamera, startCamera } from "./decoder.js";
import { normalizePayload } from "./payload.js";

const maxFileSize = 8 * 1024 * 1024;

function init(container) {
  const find = (key) => container.querySelector("[data-qr-" + key + "]");
  const dialog = container.querySelector("dialog");
  const target = document.getElementById(container.dataset.target);
  if (!(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) ||
      typeof dialog?.showModal !== "function") {
    return;
  }
  const trigger = find("open");
  const camera = find("camera");
  const image = find("image");
  const file = find("file");
  const result = find("result");
  const value = find("value");
  const status = find("status");
  const reader = find("reader");
  const imageReader = find("image-reader");
  let imageScanner;
  let imageJob;
  let cameraJob;
  let attempt = 0;

  function setStatus(key = "") {
    status.textContent = container.dataset[key] || "";
  }

  function clearResult() {
    result.hidden = true;
    value.textContent = "";
  }

  function syncControls() {
    camera.disabled = Boolean(cameraJob);
    image.disabled = Boolean(imageJob);
  }

  function showResult(raw) {
    const text = normalizePayload(raw, container.dataset.scanType, target, window.location.origin);
    if (text === null) {
      setStatus("invalidResult");
      return;
    }
    value.textContent = text;
    result.hidden = false;
    setStatus("resultReady");
  }

  function beginAttempt() {
    const current = ++attempt;
    clearResult();
    setStatus("loading");
    return () => container.isConnected && dialog.open && current === attempt;
  }

  function stopCamera(job) {
    job.cancelled = true;
    if (job.starting) {
      return;
    }
    job.closing ??= releaseCamera(job.scanner, reader, job.started).finally(() => {
      delete reader.dataset.scanning;
      cameraJob = undefined;
      syncControls();
    });
    return job.closing;
  }

  async function openCamera() {
    if (!dialog.open || cameraJob) {
      return;
    }
    const isCurrent = beginAttempt();
    if (!navigator.mediaDevices?.getUserMedia) {
      setStatus("noCamera");
      return;
    }
    const job = { starting: true };
    cameraJob = job;
    syncControls();
    let decoderReady = false;
    try {
      job.scanner = await createScanner(container.dataset.decoder, reader.id);
      decoderReady = true;
      if (!isCurrent() || job.cancelled) {
        return;
      }
      reader.dataset.scanning = "";
      let decoded;
      await startCamera(job.scanner, (text) => {
        if (job.cancelled || !isCurrent() || decoded !== undefined) {
          return;
        }
        decoded = text;
        if (job.started) {
          void finishCamera();
        }
      });
      job.started = true;
      job.starting = false;
      if (decoded !== undefined) {
        await finishCamera();
      } else if (isCurrent() && !job.cancelled) {
        setStatus("cameraActive");
      }

      async function finishCamera() {
        await stopCamera(job);
        if (isCurrent()) {
          showResult(decoded);
        }
      }
    } catch {
      if (isCurrent()) {
        setStatus(decoderReady ? "noCamera" : "decoderError");
      }
    } finally {
      job.starting = false;
      if (!job.started || job.cancelled || !isCurrent()) {
        await stopCamera(job);
      }
    }
  }

  async function openImage() {
    const selected = file.files[0];
    file.value = "";
    if (!selected || !dialog.open || imageJob) {
      return;
    }
    const isCurrent = beginAttempt();
    if (cameraJob) {
      void stopCamera(cameraJob);
    }
    if (!selected.size || selected.size > maxFileSize || (selected.type && !selected.type.startsWith("image/"))) {
      setStatus("invalidFile");
      return;
    }
    imageJob = true;
    syncControls();
    try {
      imageScanner ??= await createScanner(container.dataset.decoder, imageReader.id);
      if (isCurrent()) {
        const text = await readImage(imageScanner, selected, isCurrent);
        if (isCurrent()) {
          showResult(text);
        }
      }
    } catch {
      if (isCurrent()) {
        setStatus(imageScanner ? "noCode" : "decoderError");
      }
    } finally {
      imageJob = false;
      syncControls();
    }
  }

  function reset() {
    ++attempt;
    clearResult();
    setStatus();
    if (cameraJob) {
      void stopCamera(cameraJob);
    }
  }

  trigger.addEventListener("click", () => {
    reset();
    dialog.showModal();
    syncControls();
  });
  find("close").addEventListener("click", () => {
    reset();
    dialog.close();
  });
  dialog.addEventListener("cancel", reset);
  dialog.addEventListener("close", () => {
    if (!dialog.open) {
      reset();
    }
  });
  camera.addEventListener("click", openCamera);
  image.addEventListener("click", () => file.click());
  file.addEventListener("change", openImage);
  find("use").addEventListener("click", () => {
    if (result.hidden || target.disabled || target.readOnly) {
      return;
    }
    target.value = value.textContent;
    target.dispatchEvent(new Event("input", { bubbles: true }));
    target.dispatchEvent(new Event("change", { bubbles: true }));
    dialog.close();
    target.focus();
    target.dispatchEvent(new CustomEvent("erp:qr-filled", { bubbles: true }));
  });
  trigger.hidden = false;
  return () => {
    reset();
    if (dialog.open) dialog.close();
  };
}

// A module URL is evaluated once, even when the factory changes pages repeatedly.
// Stop any active reader on detach and let the next view use its own target.
const readers = new Map();
function renderScanners() {
  for (const [container, close] of readers) {
    if (!container.isConnected) {
      close();
      readers.delete(container);
    }
  }
  const signal = window.factoryPageSignal || window.shopPageSignal;
  if (signal?.aborted) return;
  for (const container of document.querySelectorAll("[data-erp-qr]")) {
    if (readers.has(container)) continue;
    const close = init(container);
    if (!close) continue;
    readers.set(container, close);
    signal?.addEventListener("abort", () => {
      close();
      readers.delete(container);
    }, { once: true });
  }
}
window.addEventListener("pagehide", () => {
  for (const close of readers.values()) close();
});
document.addEventListener("factory:render", renderScanners);
document.addEventListener("shop:render", renderScanners);
renderScanners();
