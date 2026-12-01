// The forum's rich-text editor — bundled to src/js/vendor/editor.bundle.js (see package.json).
//
// The writer edits formatted text: bold looks bold, a link is a link. What is STORED is the
// forum's plain-text markup (**bold**, `code`, > quote, - item, [text](url)) — the same text a
// post has always been — because the server builds every post's HTML itself, escaping the
// member's text first (models/_format.py). So the editor only ever offers what that formatter
// can express, and `toMarkup` writes the document back in exactly that vocabulary. It is a
// way of TYPING a post, not a second source of HTML.

import { Editor } from "@tiptap/core";
import Document from "@tiptap/extension-document";
import Paragraph from "@tiptap/extension-paragraph";
import Text from "@tiptap/extension-text";
import Bold from "@tiptap/extension-bold";
import Italic from "@tiptap/extension-italic";
import Code from "@tiptap/extension-code";
import CodeBlock from "@tiptap/extension-code-block";
import Blockquote from "@tiptap/extension-blockquote";
import HardBreak from "@tiptap/extension-hard-break";
import { BulletList, ListItem } from "@tiptap/extension-list";
import Link from "@tiptap/extension-link";
import { Placeholder, UndoRedo } from "@tiptap/extensions";

export function createEditor({ element, html, placeholder, onUpdate }) {
  return new Editor({
    element,
    content: html || "",
    extensions: [
      Document, Paragraph, Text, HardBreak,
      Bold, Italic, Code, CodeBlock, Blockquote, BulletList, ListItem,
      Link.configure({
        openOnClick: false,
        autolink: true,
        linkOnPaste: true,
        protocols: ["http", "https", "mailto"],
        defaultProtocol: "https",
        HTMLAttributes: { rel: "nofollow ugc noopener", target: "_blank" },
      }),
      Placeholder.configure({ placeholder: placeholder || "" }),
      UndoRedo,
    ],
    onUpdate: ({ editor }) => onUpdate && onUpdate(editor),
    onSelectionUpdate: ({ editor }) => onUpdate && onUpdate(editor, { selectionOnly: true }),
  });
}

// ---------------------------------------------------------------- serializer

function wrapText(text, marks) {
  if (!text) return "";
  const names = new Set((marks || []).map((m) => m.type));
  if (names.has("code")) return "`" + text.replace(/`/g, "'") + "`";
  // Keep edge spaces OUTSIDE the markers: "** bold**" is not bold to the formatter.
  const [, lead, core, trail] = text.match(/^(\s*)([\s\S]*?)(\s*)$/);
  if (!core) return text;
  let out = core;
  if (names.has("italic")) out = `*${out}*`;
  if (names.has("bold")) out = `**${out}**`;
  return lead + out + trail;
}

function inline(nodes) {
  let out = "";
  let i = 0;
  const list = nodes || [];
  while (i < list.length) {
    const node = list[i];
    if (node.type === "hardBreak") {
      out += "\n";
      i += 1;
      continue;
    }
    const link = (node.marks || []).find((m) => m.type === "link");
    if (link) {
      // A run of text under ONE link (it may change bold/italic inside) is one link.
      let label = "";
      while (i < list.length) {
        const cur = list[i];
        const curLink = (cur.marks || []).find((m) => m.type === "link");
        if (!curLink || curLink.attrs.href !== link.attrs.href) break;
        label += wrapText(cur.text, (cur.marks || []).filter((m) => m.type !== "link"));
        i += 1;
      }
      const href = link.attrs.href || "";
      out += label === href ? href : `[${label.replace(/[\[\]]/g, "")}](${href})`;
      continue;
    }
    out += wrapText(node.text, node.marks);
    i += 1;
  }
  return out;
}

function blocks(nodes) {
  return (nodes || []).map(block).filter((b) => b !== null).join("\n\n");
}

function block(node) {
  switch (node.type) {
    case "paragraph":
      return inline(node.content);
    case "codeBlock":
      return "```\n" + (node.content || []).map((t) => t.text || "").join("") + "\n```";
    case "blockquote":
      return blocks(node.content).split("\n").map((line) => (line ? `> ${line}` : ">")).join("\n");
    case "bulletList":
      return (node.content || []).map(listItem).join("\n");
    default:
      return node.content ? blocks(node.content) : null;
  }
}

function listItem(item) {
  // The formatter's list items are one line each: nested content is flattened into it.
  const text = (item.content || [])
    .map((child) => (child.type === "bulletList" ? (child.content || []).map(listItem).join(" ") : block(child)))
    .join(" ")
    .replace(/\n+/g, " ")
    .replace(/^- /, "");
  return `- ${text}`;
}

export function toMarkup(editor) {
  return blocks(editor.getJSON().content).replace(/\n{3,}/g, "\n\n").trim();
}
