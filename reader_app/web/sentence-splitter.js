/* Compatibility entry for Node consumers. Both HTTP pages serve the canonical
 * synthesis/web/sentence-splitter.js directly; no duplicate splitting logic.
 */
if (typeof module === "object" && module.exports) {
  module.exports = require("../../synthesis/web/sentence-splitter.js");
} else if (typeof globalThis.SentenceSplitter === "undefined") {
  throw new Error("Load the shared sentence-splitter.js from the application server.");
}
