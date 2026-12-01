// Fixture for test_editor_round_trip.py: open each post's server-rendered HTML in the editor
// bundle (under jsdom) and print what the editor would post back. Args: <bundle> <app dir>
// <json of [html, ...]>. Prints a JSON array of markup.
import { createRequire } from "module";

const [bundle, appDir, payload] = process.argv.slice(2);
const require = createRequire(`${appDir}/package.json`);
const { JSDOM } = require("jsdom");
const dom = new JSDOM("<!doctype html><body></body>");
for (const key of ["window", "document", "navigator", "Node", "HTMLElement", "getComputedStyle", "MutationObserver",
  "DOMParser", "Element", "Text", "Range", "Selection", "KeyboardEvent", "MouseEvent", "ClipboardEvent", "DragEvent", "InputEvent"]) {
  if (dom.window[key] && !globalThis[key]) globalThis[key] = dom.window[key];
}
const { createEditor, toMarkup } = await import(bundle);
const out = JSON.parse(payload).map((html) => {
  const element = document.createElement("div");
  document.body.appendChild(element);
  const editor = createEditor({ element, html });
  const markup = toMarkup(editor);
  editor.destroy();
  return markup;
});
process.stdout.write(JSON.stringify(out));
