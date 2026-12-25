const decoderTimeoutMs = 10_000;
const imageTimeoutMs = 12_000;
const cameraStopTimeoutMs = 1500;
const cameraPlaybackTimeoutMs = 750;
const maxImagePixels = 4_000_000;
const maxImageDimension = 2400;
let decoderLoad;

function withDeadline(operation, milliseconds) {
  let timer;
  const deadline = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error("QR operation timed out")), milliseconds);
  });
  return Promise.race([operation, deadline]).finally(() => clearTimeout(timer));
}

function loadDecoder(url) {
  if (window.Html5Qrcode && window.Html5QrcodeSupportedFormats) {
    return Promise.resolve();
  }
  if (!decoderLoad) {
    const script = document.createElement("script");
    const ready = new Promise((resolve, reject) => {
      script.onload = () => {
        if (window.Html5Qrcode && window.Html5QrcodeSupportedFormats) {
          resolve();
        } else {
          reject(new Error("QR decoder script did not register"));
        }
      };
      script.onerror = () => reject(new Error("QR decoder script could not be loaded"));
      script.src = url;
      document.head.append(script);
    });
    decoderLoad = withDeadline(ready, decoderTimeoutMs).catch((error) => {
      script.remove();
      decoderLoad = undefined;
      throw error;
    }).finally(() => {
      script.onload = null;
      script.onerror = null;
    });
  }
  return decoderLoad;
}

export async function createScanner(url, readerId) {
  await loadDecoder(url);
  return new window.Html5Qrcode(readerId, {
    formatsToSupport: [window.Html5QrcodeSupportedFormats.QR_CODE],
    verbose: false,
  });
}

export function startCamera(scanner, onDecode) {
  return scanner.start({ facingMode: "environment" }, {
    fps: 8,
    qrbox: (width, height) => {
      // A dialog closed during camera permission may have a zero-sized reader.
      const size = Math.max(50, Math.floor(Math.min(width, height) * 0.8));
      return { width: size, height: size };
    },
  }, onDecode, () => {});
}

function settleInitialPlayback(video) {
  return new Promise((resolve) => {
    const timer = setTimeout(finish, cameraPlaybackTimeoutMs);
    function finish() {
      clearTimeout(timer);
      video.removeEventListener("playing", playing, true);
      resolve();
    }
    function playing(event) {
      // Cleanup can start before the library's video.play() promise has resolved.
      event.stopImmediatePropagation();
      setTimeout(finish, 0);
    }
    video.addEventListener("playing", playing, true);
  });
}

export async function releaseCamera(scanner, reader, started) {
  const video = reader.querySelector("video");
  const stream = video?.srcObject;
  try {
    if (started) {
      if (video && !scanner.isScanning) {
        await settleInitialPlayback(video);
      }
      await withDeadline(scanner.stop(), cameraStopTimeoutMs);
    }
  } catch {
    // The browser or device may have ended the stream first.
  } finally {
    for (const track of stream?.getTracks() || []) {
      track.stop();
    }
    reader.replaceChildren();
  }
}

async function prepareImage(file) {
  const objectUrl = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = objectUrl;
    await withDeadline(image.decode(), imageTimeoutMs);
    const { naturalWidth: width, naturalHeight: height } = image;
    const scale = Math.min(1, maxImageDimension / Math.max(width, height),
      Math.sqrt(maxImagePixels / (width * height)));
    if (scale === 1) {
      return file;
    }
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.floor(width * scale));
    canvas.height = Math.max(1, Math.floor(height * scale));
    canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!blob) {
      throw new Error("QR image could not be resized");
    }
    return new File([blob], "qr-image.png", { type: blob.type });
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

export async function readImage(scanner, file, stillCurrent) {
  try {
    const image = await prepareImage(file);
    if (!stillCurrent()) {
      return;
    }
    return await withDeadline(scanner.scanFile(image, false), imageTimeoutMs);
  } finally {
    scanner.clear();
  }
}
