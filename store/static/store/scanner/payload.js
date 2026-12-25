const maxTextLength = 600;
const orderList = /^\/(?:factory|shop|finance)\/orders\/?$/;
const orderDetail = /^\/(?:factory|shop|finance)\/orders\/([0-9]{1,19})\/?$/;
const productPath = /^\/(?:factory\/products(?:\/incoming|\/[0-9]+)?|shop(?:\/products\/[0-9]+)?)\/?$/;

function referenceFromUrl(value, kind, origin) {
  if (!/^(?:https?:\/\/|\/(?!\/))/i.test(value)) {
    return value;
  }
  let url;
  try {
    url = new URL(value, origin);
  } catch {
    return value;
  }
  if (url.origin !== origin) {
    return value;
  }
  if (kind === "order" || kind === "assistant") {
    const order = url.pathname.match(orderDetail);
    if (order) {
      return "SO-" + order[1].replace(/^0+(?=\d)/, "").padStart(6, "0");
    }
    if (orderList.test(url.pathname)) {
      return url.searchParams.get("order_number") || url.searchParams.get("q") || value;
    }
  }
  if (!productPath.test(url.pathname)) {
    return value;
  }
  if (kind === "asin" || kind === "sku") {
    return url.searchParams.get(kind) || value;
  }
  return url.searchParams.get("sku") || url.searchParams.get("asin") || url.searchParams.get("q") || value;
}

export function normalizePayload(raw, kind, target, origin) {
  let text = raw.trim();
  if (kind !== "text") {
    text = referenceFromUrl(text, kind, origin).trim();
  }
  const limit = target.maxLength >= 0 ? Math.min(maxTextLength, target.maxLength) : maxTextLength;
  const unsupportedChar = [...text].some((char) => {
    const code = char.charCodeAt(0);
    return (code < 32 && code !== 9 && code !== 10 && code !== 13) || code === 127;
  });
  if (!text || text.length > limit || unsupportedChar ||
      (target instanceof HTMLInputElement && /[\r\n]/.test(text))) {
    return null;
  }
  return text;
}
