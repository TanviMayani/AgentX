/**
 * Converts verbose Playwright MCP Markdown/YAML logs into clean, readable text
 * for Execution Timeline and Saved Steps without exposing internal log paths.
 */
export function formatStepResult(rawText) {
  if (!rawText) return "";
  const text = String(rawText).trim();
  if (!text) return "";

  const isPlaywrightDump =
    text.includes("### Ran Playwright code") ||
    text.includes("### Page") ||
    text.includes("### Snapshot") ||
    text.includes(".playwright-mcp");

  // Playwright MCP often returns a JSON object like {"url":...,"title":...}
  // followed by a huge page snapshot/menu dump. Keep only the short summary.
  const jsonSummary = text.match(/^\s*\{\s*"url"\s*:\s*"([^"]*)"\s*,\s*"title"\s*:\s*"([^"]*)"\s*\}/);
  if (jsonSummary) {
    const url = jsonSummary[1].trim();
    const title = jsonSummary[2].trim();
    if (title && url) return `${title} (${url})`;
    if (url) return `Loaded ${url}`;
    if (title) return title;
  }

  if (!isPlaywrightDump) {
    // Strip stray Markdown heading markers cleanly while keeping useful text intact.
    const cleaned = text.replace(/^#{1,6}\s+/gm, "").trim();
    return cleaned.length > 300 ? cleaned.slice(0, 300).trim() + "…" : cleaned;
  }

  const urlMatch = text.match(/Page URL:\s*(.+)/i);
  const titleMatch = text.match(/Page Title:\s*(.+)/i);
  const errorMatch =
    text.match(/###\s*Error\s*\n+([^\n]+)/i) ||
    text.match(/\b(TimeoutError|net::ERR_[^\s]+|Error):\s*([^\n]+)/);

  const pageUrl = urlMatch ? urlMatch[1].trim() : "";
  const pageTitle = titleMatch ? titleMatch[1].trim() : "";

  const parts = [];
  if (pageTitle && pageUrl) {
    parts.push(`${pageTitle} (${pageUrl})`);
  } else if (pageUrl) {
    parts.push(`Loaded ${pageUrl}`);
  } else if (pageTitle) {
    parts.push(pageTitle);
  }

  if (text.includes("### Snapshot") || text.includes("```yaml")) {
    parts.push("Page snapshot captured.");
  }

  if (errorMatch && !errorMatch[0].includes("Console:")) {
    parts.push(errorMatch[0].trim());
  }

  if (parts.length > 0) {
    return parts.join(" · ");
  }

  // Fallback: strip code blocks, ### headers, and .playwright-mcp file paths.
  const cleaned = text
    .replace(/```[\s\S]*?```/g, "")
    .replace(/^#{1,6}\s+.*$/gm, "")
    .replace(/[^\s]*\.playwright-mcp[^\s]*/gi, "")
    .replace(/\s+/g, " ")
    .trim();

  return cleaned || "Browser operation completed.";
}
