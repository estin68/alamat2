"use strict";

async function decodeRiderQR(image, signal) {
  await image.decode();
  if (signal.aborted) return null;
  const canvas = document.createElement("canvas");
  const width = canvas.width = image.naturalWidth;
  const height = canvas.height = image.naturalHeight;
  const context = canvas.getContext("2d");
  context.drawImage(image, 0, 0);
  const pixels = context.getImageData(0, 0, width, height);
  return jsQR(pixels.data, width, height, { inversionAttempts: "dontInvert" })?.data ?? null;
}
