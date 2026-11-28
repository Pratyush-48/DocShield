export const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;

const ALLOWED_EXTENSIONS = [".pdf", ".docx", ".png", ".jpg", ".jpeg", ".webp", ".bmp"];

export const ACCEPT_ATTRIBUTE = ALLOWED_EXTENSIONS.join(",");

export function validateFile(file) {
  const name = file.name.toLowerCase();
  if (!ALLOWED_EXTENSIONS.some((extension) => name.endsWith(extension))) {
    return "Unsupported file type. Use PDF, DOCX, PNG, JPG or WEBP.";
  }
  if (file.size === 0) return "The file is empty.";
  if (file.size > MAX_UPLOAD_BYTES) return "File is larger than 25 MB.";
  return null;
}
