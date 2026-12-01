// ForumVote — the vote/like control beside every forum post.
//
// Auto-discovered by the islands framework (every module's static/src/js/components.js is
// loaded on public pages) and hydrated wherever the topic template emits
// <div data-component="ForumVote" data-props='{...}'>. The server-rendered fallback inside
// that div is the plain score, so the page reads correctly before (or without) JavaScript.
//
// The server is the authority: it decides whether this member may vote, and answers with
// the post's new score and this member's own vote, which is all the control displays.

const { registry, useState, html, toast } = window.fullfinity;

const STYLES = `
.forum-vote { display: flex; flex-direction: column; align-items: center; gap: 2px; }
.forum-vote button { border: 0; background: transparent; padding: 2px 6px; line-height: 1;
  color: var(--bs-secondary-color); border-radius: 6px; cursor: pointer; font-size: 1.15rem; }
.forum-vote button:hover:not(:disabled) { background: var(--bs-tertiary-bg); color: var(--bs-body-color); }
.forum-vote button.is-on { color: var(--bs-primary); }
.forum-vote button:disabled { cursor: default; opacity: .55; }
.forum-vote .forum-vote-score { font-weight: 700; min-width: 2ch; text-align: center; }
`;

let stylesInjected = false;
function injectStyles() {
  if (stylesInjected) return;
  const tag = document.createElement("style");
  tag.textContent = STYLES;
  document.head.appendChild(tag);
  stylesInjected = true;
}

registry.component("ForumVote", function (props) {
  const { url, can_vote = false, allow_down = false, signed_in = false, labels = {} } = props;
  const [score, setScore] = useState(props.score || 0);
  const [mine, setMine] = useState(props.mine || 0);
  const [busy, setBusy] = useState(false);
  injectStyles();

  const vote = async (value) => {
    if (!signed_in) {
      toast.show({ type: "info", message: labels.sign_in });
      return;
    }
    if (!can_vote || busy) return;
    setBusy(true);
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value }),
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok && data.ok) {
        setScore(data.score);
        setMine(data.mine);
      } else if (data.error) {
        toast.error(data.error);
      }
    } catch (_err) {
      // A dropped connection leaves the count as it was; the next click tries again.
    } finally {
      setBusy(false);
    }
  };

  const disabled = signed_in && !can_vote;
  return html`
    <div class="forum-vote">
      <button type="button" class=${mine === 1 ? "is-on" : ""} disabled=${disabled || busy}
              title=${labels.up} aria-label=${labels.up} aria-pressed=${mine === 1}
              onClick=${() => vote(1)}>
        <i class=${allow_down ? "bi bi-caret-up-fill" : (mine === 1 ? "bi bi-heart-fill" : "bi bi-heart")}></i>
      </button>
      <span class="forum-vote-score">${score}</span>
      ${allow_down && html`
        <button type="button" class=${mine === -1 ? "is-on" : ""} disabled=${disabled || busy}
                title=${labels.down} aria-label=${labels.down} aria-pressed=${mine === -1}
                onClick=${() => vote(-1)}>
          <i class="bi bi-caret-down-fill"></i>
        </button>`}
    </div>`;
});


// ForumEditor — the post box: a rich-text editor (bold looks bold, a link is a link).
//
// What it posts is unchanged: the `content` field carries the forum's plain-text markup,
// written by the editor bundle's `toMarkup`, and the server turns that into a post's HTML
// itself, escaping the member's text first. The editor is a way of typing a post, never a
// source of HTML. The bundle (Tiptap) is loaded only on a page with a post box; until it
// arrives — or without JavaScript — the plain box works and posts the same field.

const { useRef: useEditorRef, useEffect: useEditorEffect } = window.fullfinity;

const EDITOR_STYLES = `
.forum-rte { border: 1px solid var(--bs-border-color); border-radius: var(--bs-border-radius, .375rem); background: var(--bs-body-bg); }
.forum-rte:focus-within { border-color: var(--bs-primary); box-shadow: 0 0 0 .2rem color-mix(in srgb, var(--bs-primary) 20%, transparent); }
.forum-rte-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 2px; padding: 4px 6px; border-bottom: 1px solid var(--bs-border-color); }
.forum-rte-bar button { border: 0; background: transparent; color: var(--bs-secondary-color); border-radius: 6px; padding: 5px 8px; line-height: 1; cursor: pointer; }
.forum-rte-bar button:hover:not(:disabled) { background: var(--bs-tertiary-bg); color: var(--bs-body-color); }
.forum-rte-bar button.is-active { background: var(--bs-tertiary-bg); color: var(--bs-primary); }
.forum-rte-bar button:disabled { opacity: .4; cursor: default; }
.forum-rte-sep { width: 1px; align-self: stretch; margin: 3px 4px; background: var(--bs-border-color); }
.forum-rte-link { display: flex; gap: 6px; align-items: center; padding: 6px; border-bottom: 1px solid var(--bs-border-color); background: var(--bs-tertiary-bg); }
.forum-rte-link input { flex: 1; min-width: 0; }
.forum-rte .ProseMirror { padding: .6rem .75rem; outline: none; overflow-wrap: anywhere; min-height: var(--forum-rte-min, 8rem); }
.forum-rte .ProseMirror p { margin: 0 0 .5rem; }
.forum-rte .ProseMirror p:last-child { margin-bottom: 0; }
.forum-rte .ProseMirror pre { background: var(--bs-tertiary-bg); padding: .6rem .8rem; border-radius: .375rem; font-size: .9em; }
.forum-rte .ProseMirror code { font-size: .9em; }
.forum-rte .ProseMirror blockquote { border-inline-start: 3px solid var(--bs-border-color); padding-inline-start: .75rem; color: var(--bs-secondary-color); margin: 0 0 .5rem; }
.forum-rte .ProseMirror ul { padding-inline-start: 1.4rem; margin-bottom: .5rem; }
.forum-rte .ProseMirror p.is-editor-empty:first-child::before { content: attr(data-placeholder); color: var(--bs-secondary-color); float: inline-start; height: 0; pointer-events: none; }
.forum-rte textarea { border: 0; box-shadow: none !important; border-radius: 0 0 var(--bs-border-radius, .375rem) var(--bs-border-radius, .375rem); }
`;

let editorStylesInjected = false;
function injectEditorStyles() {
  if (editorStylesInjected) return;
  const tag = document.createElement("style");
  tag.textContent = EDITOR_STYLES;
  document.head.appendChild(tag);
  editorStylesInjected = true;
}

const IS_MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || "");
const MOD = IS_MAC ? "⌘" : "Ctrl+";

let bundlePromise = null;
function loadEditorBundle(url) {
  if (!bundlePromise) bundlePromise = import(url);
  return bundlePromise;
}

// Plain text typed into the fallback box before the editor arrived, as editor content.
function plainToHtml(text) {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  return text.split(/\n{2,}/).map((p) => `<p>${esc(p).replace(/\n/g, "<br>")}</p>`).join("");
}

function normalizeHref(raw) {
  const value = (raw || "").trim();
  if (!value) return "";
  if (/^(https?:\/\/|mailto:)/i.test(value)) return value;
  if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) return `mailto:${value}`;
  if (/^[a-z][a-z0-9+.-]*:/i.test(value)) return ""; // javascript:, data:, … are not links
  return `https://${value}`;
}

registry.component("ForumEditor", function (props) {
  const { name = "content", id, placeholder = "", rows = 6, bundle_url, labels = {} } = props;
  const [markup, setMarkup] = useState(props.value || "");
  const [ready, setReady] = useState(false);
  const [, setTick] = useState(0);
  const [linkOpen, setLinkOpen] = useState(false);
  const [linkValue, setLinkValue] = useState("");
  const hostRef = useEditorRef(null);
  const editorRef = useEditorRef(null);
  const markupRef = useEditorRef(markup);
  markupRef.current = markup;
  injectEditorStyles();

  useEditorEffect(() => {
    let cancelled = false;
    loadEditorBundle(bundle_url).then(({ createEditor, toMarkup }) => {
      if (cancelled || !hostRef.current) return;
      const typed = markupRef.current;
      const html = typed === (props.value || "") ? props.html || "" : plainToHtml(typed);
      const editor = createEditor({
        element: hostRef.current,
        html,
        placeholder,
        onUpdate: (ed, info) => {
          if (!info || !info.selectionOnly) setMarkup(toMarkup(ed));
          setTick((n) => n + 1); // toolbar active states follow the cursor
        },
      });
      editorRef.current = editor;
      setReady(true);
    }).catch(() => { /* the plain box stays, and still posts */ });
    return () => {
      cancelled = true;
      if (editorRef.current) editorRef.current.destroy();
    };
  }, []);

  const editor = editorRef.current;
  const run = (fn) => () => { if (editor) fn(editor.chain().focus()).run(); };
  const active = (nameOrAttrs) => (editor ? editor.isActive(nameOrAttrs) : false);

  const openLink = () => {
    if (!editor) return;
    setLinkValue(editor.getAttributes("link").href || "");
    setLinkOpen(true);
  };
  const applyLink = () => {
    const href = normalizeHref(linkValue);
    const chain = editor.chain().focus().extendMarkRange("link");
    if (href) {
      if (editor.state.selection.empty && !editor.isActive("link")) {
        chain.insertContent({ type: "text", text: linkValue.trim(), marks: [{ type: "link", attrs: { href } }] }).run();
      } else {
        chain.setLink({ href }).run();
      }
    } else {
      chain.unsetLink().run();
    }
    setLinkOpen(false);
  };

  const onKeyDown = (event) => {
    const mod = IS_MAC ? event.metaKey : event.ctrlKey;
    if (!mod) return;
    if (event.key.toLowerCase() === "k") {
      event.preventDefault();
      openLink();
    } else if (event.key === "Enter") {
      const form = hostRef.current && hostRef.current.closest("form");
      if (form) {
        event.preventDefault();
        if (form.requestSubmit) form.requestSubmit(); else form.submit();
      }
    }
  };

  const tool = (key, icon, label, onClick, isActive, shortcut) => html`
    <button type="button" class=${isActive ? "is-active" : ""} disabled=${!ready}
            title=${shortcut ? `${label} (${MOD}${shortcut})` : label} aria-label=${label} aria-pressed=${!!isActive}
            onMouseDown=${(e) => e.preventDefault()} onClick=${onClick}>
      <i class=${`bi ${icon}`}></i>
    </button>`;

  return html`
    <div class="forum-rte" style=${`--forum-rte-min: ${Math.max(3, rows) * 1.5}rem`}>
      <div class="forum-rte-bar" role="toolbar" aria-label=${labels.toolbar}>
        ${tool("bold", "bi-type-bold", labels.bold, run((c) => c.toggleBold()), active("bold"), "B")}
        ${tool("italic", "bi-type-italic", labels.italic, run((c) => c.toggleItalic()), active("italic"), "I")}
        ${tool("code", "bi-code", labels.code, run((c) => c.toggleCode()), active("code"))}
        ${tool("link", "bi-link-45deg", labels.link, openLink, active("link") || linkOpen, "K")}
        <span class="forum-rte-sep" aria-hidden="true"></span>
        ${tool("list", "bi-list-ul", labels.list, run((c) => c.toggleBulletList()), active("bulletList"))}
        ${tool("quote", "bi-quote", labels.quote, run((c) => c.toggleBlockquote()), active("blockquote"))}
        ${tool("codeblock", "bi-code-square", labels.code_block, run((c) => c.toggleCodeBlock()), active("codeBlock"))}
      </div>
      ${linkOpen && html`
        <div class="forum-rte-link">
          <input type="url" class="form-control form-control-sm" placeholder="https://" value=${linkValue} autoFocus
                 aria-label=${labels.link_address}
                 onInput=${(e) => setLinkValue(e.target.value)}
                 onKeyDown=${(e) => {
                   if (e.key === "Enter") { e.preventDefault(); applyLink(); }
                   if (e.key === "Escape") { e.preventDefault(); setLinkOpen(false); editor && editor.commands.focus(); }
                 }} />
          <button type="button" class="btn btn-sm btn-primary" onClick=${applyLink}>${labels.apply}</button>
          ${active("link") && html`<button type="button" class="btn btn-sm btn-outline-secondary"
              onClick=${() => { editor.chain().focus().extendMarkRange("link").unsetLink().run(); setLinkOpen(false); }}>${labels.remove_link}</button>`}
          <button type="button" class="btn btn-sm btn-link text-body-secondary" onClick=${() => setLinkOpen(false)}>${labels.cancel}</button>
        </div>`}
      <div ref=${hostRef} hidden=${!ready} onKeyDown=${onKeyDown}></div>
      ${/* The field the form posts. Visible (and typed into) only until the editor arrives. */ ""}
      <textarea id=${id} name=${name} rows=${rows} class="form-control" placeholder=${placeholder}
                value=${markup} hidden=${ready} onInput=${(e) => setMarkup(e.target.value)}></textarea>
    </div>`;
});


// ForumReportDialog — one per topic page. Turns every post's "Report" link (which, without
// JavaScript, opens a report page) into a dialog over the page. It submits the same form to
// the same address, so the server's checks and the confirmation are unchanged.

const REPORT_STYLES = `
.forum-report-dialog { border: 0; border-radius: var(--bs-border-radius-lg, .5rem); padding: 0; width: min(440px, calc(100vw - 32px));
  background: var(--bs-body-bg); color: var(--bs-body-color); box-shadow: 0 1rem 3rem rgba(0,0,0,.25); }
.forum-report-dialog::backdrop { background: rgba(0,0,0,.45); }
.forum-report-dialog .frd-head { display: flex; align-items: center; justify-content: space-between; padding: 1rem 1.25rem .5rem; }
.forum-report-dialog .frd-body { padding: .25rem 1.25rem 1rem; }
.forum-report-dialog .frd-reason { display: flex; gap: .6rem; padding: .55rem .7rem; border: 1px solid var(--bs-border-color);
  border-radius: .5rem; margin-bottom: .45rem; cursor: pointer; }
.forum-report-dialog .frd-reason:has(input:checked) { border-color: var(--bs-danger); background: var(--bs-danger-bg-subtle); }
.forum-report-dialog .frd-reason input { margin-top: .2rem; }
.forum-report-dialog .frd-foot { display: flex; justify-content: flex-end; gap: .5rem; padding: .75rem 1.25rem 1.25rem; }
`;

let reportStylesInjected = false;

registry.component("ForumReportDialog", function (props) {
  const { reasons = [], labels = {} } = props;
  const [postId, setPostId] = useState(null);
  const dialogRef = useEditorRef(null);

  if (!reportStylesInjected) {
    const tag = document.createElement("style");
    tag.textContent = REPORT_STYLES;
    document.head.appendChild(tag);
    reportStylesInjected = true;
  }

  useEditorEffect(() => {
    const onClick = (event) => {
      const link = event.target.closest && event.target.closest("[data-forum-report]");
      if (!link || !dialogRef.current || typeof dialogRef.current.showModal !== "function") return;
      event.preventDefault();
      setPostId(link.getAttribute("data-forum-report"));
      dialogRef.current.showModal();
    };
    document.addEventListener("click", onClick);
    return () => document.removeEventListener("click", onClick);
  }, []);

  const close = () => dialogRef.current && dialogRef.current.close();

  return html`
    <dialog ref=${dialogRef} class="forum-report-dialog" aria-labelledby="frd-title"
            onClick=${(e) => { if (e.target === dialogRef.current) close(); }}>
      <form method="post" action=${postId ? `/forum/post/${postId}/report` : "#"}>
        <div class="frd-head">
          <h2 id="frd-title" class="h5 fw-bold mb-0">${labels.title}</h2>
          <button type="button" class="btn-close" aria-label=${labels.close} onClick=${close}></button>
        </div>
        <div class="frd-body">
          <div class="fw-semibold small mb-2">${labels.question}</div>
          ${reasons.map((reason, index) => html`
            <label class="frd-reason" key=${reason.value}>
              <input class="form-check-input" type="radio" name="reason" value=${reason.value} checked=${index === 0} />
              <span>
                <span class="fw-semibold d-block">${reason.label}</span>
                <span class="small text-body-secondary">${reason.hint}</span>
              </span>
            </label>`)}
          <label class="form-label small fw-semibold mt-2 mb-1" for="frd-note">
            ${labels.note} <span class="fw-normal text-body-secondary">${labels.optional}</span>
          </label>
          <textarea id="frd-note" name="note" rows="2" maxlength="2000" class="form-control"></textarea>
        </div>
        <div class="frd-foot">
          <button type="button" class="btn btn-outline-secondary" onClick=${close}>${labels.cancel}</button>
          <button type="submit" class="btn btn-danger">${labels.send}</button>
        </div>
      </form>
    </dialog>`;
});
