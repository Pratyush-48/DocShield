const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

const STATUS_MESSAGES = {
  413: "File is larger than 25 MB.",
  429: "Too many requests. Try again shortly.",
};

async function readError(response) {
  const fallback = STATUS_MESSAGES[response.status] ?? "Request failed.";
  try {
    const body = await response.json();
    return body.error ?? fallback;
  } catch {
    return fallback;
  }
}

async function post(path, form) {
  let response;
  try {
    response = await fetch(`${API_URL}${path}`, { method: "POST", body: form });
  } catch {
    throw new Error("Cannot reach the server. Check your connection and try again.");
  }
  if (!response.ok) throw new Error(await readError(response));
  return response;
}

export async function fetchCapabilities() {
  try {
    const response = await fetch(`${API_URL}/api/health`);
    if (!response.ok) return { ai: false };
    const body = await response.json();
    return { ai: body.ai === true };
  } catch {
    return { ai: false };
  }
}

// Resolves to { kind, pages, detections, paragraphs?, warning? }
//   kind: "pdf", "image" or "docx"
//   pages: [{ index, width, height, image }]
//   detections: [{ id, page, text, category, box: [x0, y0, x1, y1] or null }]
//   paragraphs: docx only. Box values are fractions (0 to 1) of the page size.
export async function analyzeFile(file, options) {
  const form = new FormData();
  form.append("file", file);
  form.append("keywords", options.keywords);
  form.append("use_ai", String(options.useAi));
  if (options.categories) form.append("categories", options.categories.join(","));

  const response = await post("/api/analyze", form);
  return await response.json();
}

export async function redactFile(file, boxes, terms) {
  const form = new FormData();
  form.append("file", file);
  form.append("boxes", JSON.stringify(boxes));
  form.append("terms", JSON.stringify(terms));

  const response = await post("/api/redact", form);
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const match = /filename="([^"]+)"/.exec(disposition);
  return { blob: await response.blob(), filename: match?.[1] ?? "redacted" };
}

export function toRegion(box) {
  return { page: box.page, x0: box.x0, y0: box.y0, x1: box.x1, y1: box.y1 };
}
