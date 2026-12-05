// SurveyTaker — the public survey-taking island.
//
// Auto-discovered by the framework (every module's static/src/js/components.js
// is loaded on public pages) and hydrated wherever the taking template emits
// <div data-component="SurveyTaker" data-props='{...}'>.
//
// It mirrors the server's branching/validation for instant UX, but the server
// (Survey.record_response) is always the authority — it re-derives which
// questions were visible/required and ignores answers to hidden ones.

const { registry, useState, useMemo, useEffect, useRef, html, t, tPlural } = window.fullfinity;

const STYLES = `
.svq { color: var(--theme-text, #1a1a1a); }
.svq-card { background: var(--theme-surface,#fff); border:1px solid var(--theme-border,#e5e7eb);
  border-radius: var(--theme-border_radius,10px); padding: 28px 28px 22px; box-shadow: 0 1px 3px rgba(0,0,0,.06); }
.svq-title { font-size: 22px; font-weight: 700; margin: 0 0 6px; }
.svq-sub { opacity: .7; margin: 0 0 18px; line-height: 1.5; }
.svq-progress { height: 6px; background: var(--theme-border,#e5e7eb); border-radius: 6px; margin-bottom: 22px; overflow: hidden; }
.svq-progress > span { display:block; height:100%; background: var(--theme-primary,#111); transition: width .25s ease; }
.svq-section { margin: 4px 0 18px; padding-top: 14px; border-top: 1px solid var(--theme-border, #e5e7eb); }
.svq-section:first-child { border-top: none; padding-top: 0; }
.svq-q { margin: 0 0 22px; }
.svq-q-label { font-weight: 600; margin-bottom: 8px; display:block; }
.svq-q-req { color: #d64545; margin-left: 3px; }
.svq-q-desc { opacity:.65; font-size: 13px; margin: -4px 0 8px; }
.svq-q-hint { opacity:.55; font-size: 12px; margin-top: 4px; }
.svq-input, .svq-textarea, .svq-select { width:100%; padding:10px 12px; font: inherit;
  border:1px solid var(--theme-border,#d1d5db); border-radius: 8px; background: var(--theme-surface,#fff); color: inherit; box-sizing:border-box; }
.svq-textarea { min-height: 96px; resize: vertical; }
.svq-opt { display:flex; align-items:center; gap:10px; padding:9px 12px; border:1px solid var(--theme-border,#e5e7eb);
  border-radius:8px; margin-bottom:8px; cursor:pointer; }
.svq-opt:hover { border-color: var(--theme-primary,#111); }
.svq-opt input { accent-color: var(--theme-primary,#111); }
.svq-scale { display:flex; flex-wrap:wrap; gap:8px; }
.svq-scale button, .svq-nps button { min-width:44px; height:44px; border:1px solid var(--theme-border,#d1d5db);
  border-radius:8px; background:var(--theme-surface,#fff); color:inherit; cursor:pointer; font:inherit; }
.svq-scale button.on, .svq-nps button.on { background: var(--theme-primary,#111); color:var(--theme-primary-foreground,#fff); border-color: var(--theme-primary,#111); }
.svq-star { font-size: 30px; cursor:pointer; color: var(--theme-border,#d1d5db); }
.svq-star.on { color: #f5a623; }
.svq-matrix { width:100%; border-collapse: collapse; }
.svq-matrix th, .svq-matrix td { padding:8px; text-align:center; border-bottom:1px solid var(--theme-border,#eee); }
.svq-matrix td:first-child, .svq-matrix th:first-child { text-align:left; }
.svq-rank-item { display:flex; align-items:center; justify-content:space-between; padding:9px 12px;
  border:1px solid var(--theme-border,#e5e7eb); border-radius:8px; margin-bottom:8px; }
.svq-rank-item .svq-rank-btns button { border:none; background:transparent; cursor:pointer; font-size:16px; opacity:.6; }
.svq-nav { display:flex; justify-content:space-between; margin-top:26px; gap:12px; }
.svq-btn { padding:11px 22px; border-radius:8px; border:1px solid var(--theme-border,#d1d5db);
  background:var(--theme-surface,#fff); color:inherit; font:inherit; font-weight:600; cursor:pointer; }
.svq-btn-primary { background: var(--theme-primary,#111); color:var(--theme-primary-foreground,#fff); border-color: var(--theme-primary,#111); }
.svq-btn:disabled { opacity:.5; cursor:not-allowed; }
.svq-err { color:#d64545; font-size:12px; margin-top:6px; }
.svq-timer { display:flex; justify-content:flex-end; font-size:13px; font-variant-numeric: tabular-nums; opacity:.75; margin-bottom:10px; }
.svq-timer.low { color:#b91c1c; opacity:1; font-weight:700; }
.svq-banner { background:#fff7ed; border:1px solid #fdba74; color:#9a3412; border-radius:8px; padding:10px 14px; margin-bottom:16px; font-size:13px; }
.svq-done { text-align:center; padding:26px 10px; }
.svq-done h2 { font-size:22px; margin:0 0 10px; }
.svq-score { font-size:34px; font-weight:800; margin:14px 0; }
.svq-badge { display:inline-block; padding:5px 14px; border-radius:999px; font-weight:700; font-size:13px; }
.svq-pass { background:#dcfce7; color:#166534; }
.svq-fail { background:#fee2e2; color:#991b1b; }
`;

function isEmpty(q, val) {
  const t = q.type;
  if (val === undefined || val === null || val === "") return true;
  if (Array.isArray(val)) return val.length === 0;
  if (t === "Matrix") return Object.keys(val || {}).length < (q.matrix_rows || []).length;
  return false;
}

function comparables(q, val, choiceLabel) {
  if (isEmpty(q, val)) return [];
  const t = q.type;
  if (["Single Choice", "Dropdown"].includes(t)) return [choiceLabel[val] || ""].filter(Boolean);
  if (["Multiple Choice", "Ranking"].includes(t)) return (val || []).map((id) => choiceLabel[id] || "").filter(Boolean);
  if (["Short Text", "Long Text"].includes(t)) return [String(val).trim().toLowerCase()].filter(Boolean);
  if (["Number", "Scale", "NPS"].includes(t)) return [String(val)];
  return [];
}

registry.component("SurveyTaker", function (config) {
  const questions = config.questions || [];
  const paginate = !!config.paginate_by_section;
  const isSection = (q) => q && q.display_type === "Section";
  const qById = useMemo(() => Object.fromEntries(questions.map((q) => [q.id, q])), []);
  const choiceLabel = useMemo(() => {
    const m = {};
    questions.forEach((q) => (q.choices || []).forEach((c) => (m[c.id] = (c.label || "").toLowerCase())));
    return m;
  }, []);
  // The section each question belongs to (the last section heading before it).
  const sectionOf = useMemo(() => {
    const map = {};
    let cur = null;
    for (const q of questions) { if (isSection(q)) cur = q; else map[q.id] = cur; }
    return map;
  }, []);
  // Steps: one page per section when paginating, else a single page.
  const steps = useMemo(() => {
    if (!paginate) return [{ id: "all", section: null, itemIds: questions.map((q) => q.id) }];
    const pages = [];
    let cur = { id: "p0", section: null, itemIds: [] };
    for (const q of questions) {
      if (isSection(q)) {
        if (cur.itemIds.length || cur.section) pages.push(cur);
        cur = { id: q.id, section: q, itemIds: [] };
      } else cur.itemIds.push(q.id);
    }
    if (cur.itemIds.length || cur.section) pages.push(cur);
    return pages.length ? pages : [{ id: "all", section: null, itemIds: questions.filter((q) => !isSection(q)).map((q) => q.id) }];
  }, []);

  const [phase, setPhase] = useState("intro");
  const [stepId, setStepId] = useState(steps[0] ? steps[0].id : null);
  const [answers, setAnswers] = useState({});
  const [errors, setErrors] = useState({});
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState(null);
  const [resumeToken, setResumeToken] = useState(config.resume_token || null);
  // A timed survey's clock is the server's: `seconds_left` is what remained when the page was
  // served, and the sitting it belongs to was started then — reloading does not reset it.
  const timed = config.seconds_left !== null && config.seconds_left !== undefined;
  const [secondsLeft, setSecondsLeft] = useState(timed ? config.seconds_left : null);
  const finished = useRef(false);

  // ---- branching (mirrors server) -----------------------------------------
  function triggerMatches(triggerQ, val, op, target) {
    const tgt = (target || "").trim().toLowerCase();
    const cs = comparables(triggerQ, val, choiceLabel);
    if (op === "Is Empty") return cs.length === 0;
    if (op === "Is") return cs.includes(tgt);
    if (op === "Is Not") return !cs.includes(tgt);
    if (op === "Contains") return cs.some((c) => c.includes(tgt));
    return false;
  }
  function rowVisible(q, seen) {
    if (!q) return false;
    if (seen.has(q.id)) return false;
    if (!q.conditional || !q.trigger) return true;
    const tq = qById[q.trigger.question];
    return rowVisible(tq, new Set([...seen, q.id])) &&
      triggerMatches(tq, answers[q.trigger.question], q.trigger.operator, q.trigger.value);
  }
  function itemVisible(q) {
    if (!q) return false;
    if (isSection(q)) return rowVisible(q, new Set());
    const sec = sectionOf[q.id];  // a hidden section hides its whole group
    if (sec && !rowVisible(sec, new Set())) return false;
    return rowVisible(q, new Set());
  }

  const visibleSteps = steps.filter((s) => !s.section || rowVisible(s.section, new Set()));
  const curStepPos = Math.max(0, visibleSteps.findIndex((s) => s.id === stepId));
  const curStep = visibleSteps[curStepPos] || visibleSteps[0];
  // Ordered items to render on the current page.
  const curItems = (() => {
    if (!curStep) return [];
    if (paginate) {
      const items = curStep.section ? [curStep.section] : [];
      curStep.itemIds.forEach((id) => { const q = qById[id]; if (q && itemVisible(q)) items.push(q); });
      return items;
    }
    return questions.filter(itemVisible);  // single page: sections render inline
  })();

  function setAnswer(qid, val) {
    setAnswers((a) => ({ ...a, [qid]: val }));
    setErrors((e) => (e[qid] ? { ...e, [qid]: null } : e));
  }

  function validateStep() {
    const errs = {};
    const ids = paginate ? (curStep ? curStep.itemIds : []) : questions.map((q) => q.id);
    ids.forEach((id) => {
      const q = qById[id];
      if (!q || isSection(q)) return;
      if (!itemVisible(q)) return;
      if (q.required && isEmpty(q, answers[id])) errs[id] = t("This question is required.");
    });
    setErrors(errs);
    return Object.keys(errs).length === 0;
  }

  async function autosave() {
    if (!config.autosave_url || !config.is_open) return;
    try {
      const res = await window.fullfinity.api.request(config.autosave_url, {
        method: "POST", body: { answers, resume_token: resumeToken },
      });
      if (res && res.resume_token) setResumeToken(res.resume_token);
    } catch (e) { /* autosave is best-effort */ }
  }

  useEffect(() => {
    if (!timed || phase === "done") return undefined;
    const started = Date.now();
    const initial = secondsLeft;
    const timer = setInterval(() => {
      const left = Math.max(0, initial - Math.floor((Date.now() - started) / 1000));
      setSecondsLeft(left);
      if (left === 0) clearInterval(timer);
    }, 1000);
    return () => clearInterval(timer);
  }, [phase]);

  // Out of time: submit what is there. The server grades the answers saved before the deadline,
  // so nothing is required any more.
  useEffect(() => {
    if (timed && secondsLeft === 0 && phase !== "done" && !finished.current) {
      finished.current = true;
      submit(true);
    }
  }, [secondsLeft]);

  // On a timed survey every answer is saved as it is given: it is the saved answers that count
  // if the clock runs out before the submission arrives.
  useEffect(() => {
    if (!timed || phase !== "questions") return undefined;
    const handle = setTimeout(autosave, 800);
    return () => clearTimeout(handle);
  }, [answers]);

  function clock(total) {
    const m = Math.floor(total / 60);
    const sec = String(total % 60).padStart(2, "0");
    return `${m}:${sec}`;
  }

  function goNext() {
    if (!validateStep()) return;
    autosave();
    if (curStepPos < visibleSteps.length - 1) {
      setStepId(visibleSteps[curStepPos + 1].id);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } else {
      submit();
    }
  }
  function goPrev() {
    if (curStepPos > 0) { setStepId(visibleSteps[curStepPos - 1].id); window.scrollTo({ top: 0, behavior: "smooth" }); }
  }

  async function submit(outOfTime) {
    if (!outOfTime && !validateStep()) return;
    if (!config.is_open) {
      window.fullfinity?.toast?.info(t("Preview mode — responses are not saved."));
      setResult({ ok: true, thank_you: config.thank_you_text, preview: true });
      setPhase("done");
      return;
    }
    setSubmitting(true);
    try {
      const res = await window.fullfinity.api.request(config.submit_url, {
        method: "POST", body: { answers, resume_token: resumeToken },
      });
      setResult(res);
      setPhase("done");
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      window.fullfinity?.toast?.error(e.message || t("Could not submit your response."));
    } finally {
      setSubmitting(false);
    }
  }

  // ---- file upload ---------------------------------------------------------
  async function uploadFile(qid, file) {
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      // Posted under the same link as the form (config.upload_url), so the upload carries the
      // link's access check and is filed against this survey.
      const res = await fetch(config.upload_url, { method: "POST", body: fd });
      if (!res.ok) throw new Error("Upload failed");  // i18n: diagnostic — caught below; the visitor sees the toast
      const data = await res.json();
      setAnswer(qid, data.id);
    } catch (e) {
      window.fullfinity?.toast?.error(t("File upload failed."));
    }
  }

  // ---- rendering -----------------------------------------------------------
  function renderInput(q) {
    const val = answers[q.id];
    const t = q.type;
    if (["Single Choice", "Multiple Choice"].includes(t)) {
      const multi = t === "Multiple Choice";
      return html`<div>${(q.choices || []).map((c) => html`
        <label class="svq-opt" key=${c.id}>
          <input type=${multi ? "checkbox" : "radio"} name=${"q" + q.id}
            checked=${multi ? (val || []).includes(c.id) : val === c.id}
            onChange=${() => {
              if (multi) {
                const set = new Set(val || []);
                set.has(c.id) ? set.delete(c.id) : set.add(c.id);
                setAnswer(q.id, [...set]);
              } else setAnswer(q.id, c.id);
            }} />
          <span>${c.label}</span>
        </label>`)}</div>`;
    }
    if (t === "Dropdown") {
      return html`<select class="svq-select" value=${val ?? ""} onChange=${(e) => setAnswer(q.id, e.target.value ? Number(e.target.value) : null)}>
        <option value="">${window.fullfinity.t("— Select —")}</option>
        ${(q.choices || []).map((c) => html`<option key=${c.id} value=${c.id}>${c.label}</option>`)}
      </select>`;
    }
    if (t === "Short Text") return html`<input class="svq-input" type="text" placeholder=${q.placeholder} value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value)} />`;
    if (t === "Long Text") return html`<textarea class="svq-textarea" placeholder=${q.placeholder} value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value)}></textarea>`;
    if (t === "Number") return html`<input class="svq-input" type="number" placeholder=${q.placeholder} value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value === "" ? null : Number(e.target.value))} />`;
    if (t === "Date") return html`<input class="svq-input" type="date" value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value)} />`;
    if (t === "Datetime") return html`<input class="svq-input" type="datetime-local" value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value)} />`;
    if (t === "Scale") {
      const nums = [];
      for (let n = q.scale_min; n <= q.scale_max; n++) nums.push(n);
      if (q.scale_style === "Stars") {
        return html`<div>${nums.map((n) => html`<span key=${n} class=${"svq-star" + (val >= n ? " on" : "")} onClick=${() => setAnswer(q.id, n)}>★</span>`)}</div>`;
      }
      return html`<div class="svq-scale">${nums.map((n) => html`<button key=${n} class=${val === n ? "on" : ""} onClick=${() => setAnswer(q.id, n)}>${n}</button>`)}</div>`;
    }
    if (t === "NPS") {
      const nums = [];
      for (let n = 0; n <= 10; n++) nums.push(n);
      return html`<div class="svq-nps svq-scale">${nums.map((n) => html`<button key=${n} class=${val === n ? "on" : ""} onClick=${() => setAnswer(q.id, n)}>${n}</button>`)}</div>`;
    }
    if (t === "Matrix") {
      const mv = val || {};
      return html`<table class="svq-matrix"><thead><tr><th></th>${(q.choices || []).map((c) => html`<th key=${c.id}>${c.label}</th>`)}</tr></thead>
        <tbody>${(q.matrix_rows || []).map((r) => html`<tr key=${r.id}><td>${r.label}</td>
          ${(q.choices || []).map((c) => html`<td key=${c.id}><input type="radio" name=${"m" + q.id + "_" + r.id}
            checked=${mv[r.id] === c.id} onChange=${() => setAnswer(q.id, { ...mv, [r.id]: c.id })} /></td>`)}
        </tr>`)}</tbody></table>`;
    }
    if (t === "Ranking") {
      const order = (val && val.length) ? val : (q.choices || []).map((c) => c.id);
      const labelOf = (id) => (q.choices.find((c) => c.id === id) || {}).label;
      const move = (i, d) => {
        const next = [...order];
        const j = i + d;
        if (j < 0 || j >= next.length) return;
        [next[i], next[j]] = [next[j], next[i]];
        setAnswer(q.id, next);
      };
      return html`<div>${order.map((id, i) => html`<div class="svq-rank-item" key=${id}>
        <span>${i + 1}. ${labelOf(id)}</span>
        <span class="svq-rank-btns"><button onClick=${() => move(i, -1)}>↑</button><button onClick=${() => move(i, 1)}>↓</button></span>
      </div>`)}</div>`;
    }
    if (t === "File Upload") {
      return html`<div>
        <input class="svq-input" type="file" onChange=${(e) => uploadFile(q.id, e.target.files[0])} />
        ${val ? html`<div class="svq-q-hint">${window.fullfinity.t("File attached ✓")}</div>` : ""}
      </div>`;
    }
    return html`<input class="svq-input" type="text" value=${val ?? ""} onInput=${(e) => setAnswer(q.id, e.target.value)} />`;
  }

  function renderQuestion(q) {
    if (isSection(q)) return html`<div class="svq-section" key=${q.id}>
      <h3 class="svq-title" style="font-size:17px;margin-bottom:2px">${q.title}</h3>
      ${q.description ? html`<p class="svq-sub" style="margin:0">${q.description}</p>` : ""}
    </div>`;
    return html`<div class="svq-q" key=${q.id}>
      <label class="svq-q-label">${q.title}${q.required ? html`<span class="svq-q-req">*</span>` : ""}</label>
      ${q.description ? html`<div class="svq-q-desc">${q.description}</div>` : ""}
      ${renderInput(q)}
      ${q.hint ? html`<div class="svq-q-hint">${q.hint}</div>` : ""}
      ${errors[q.id] ? html`<div class="svq-err">${errors[q.id]}</div>` : ""}
    </div>`;
  }

  // ---- screens -------------------------------------------------------------
  const style = html`<style>${STYLES}</style>`;

  if (phase === "done") {
    const r = result || {};
    return html`<div class="svq">${style}<div class="svq-card svq-done">
      <h2>${r.preview ? t("Preview complete") : t("All done!")}</h2>
      <p class="svq-sub">${r.thank_you || config.thank_you_text}</p>
      ${r.is_quiz && r.score_percentage !== undefined ? html`
        <div class="svq-score">${Math.round(r.score_percentage)}%</div>
        <span class=${"svq-badge " + (r.is_passed ? "svq-pass" : "svq-fail")}>${r.is_passed ? t("Passed") : t("Not passed")}</span>` : ""}
      ${r.certificate_url ? html`<div style="margin-top:18px"><a class="svq-btn svq-btn-primary" href=${r.certificate_url}>${t("Download certificate")}</a></div>` : ""}
    </div></div>`;
  }

  if (phase === "intro") {
    return html`<div class="svq">${style}<div class="svq-card">
      ${!config.is_open ? html`<div class="svq-banner">${t("Preview — this survey isn’t published yet, so responses won’t be saved.")}</div>` : ""}
      <h1 class="svq-title">${config.title}</h1>
      ${config.description ? html`<p class="svq-sub">${config.description}</p>` : ""}
      ${config.intro_text ? html`<p class="svq-sub">${config.intro_text}</p>` : ""}
      ${timed ? html`<p class="svq-sub">${t("The clock is running: {time} left. Answers are saved as you go, and what is saved when time runs out is submitted.", { time: clock(secondsLeft) })}</p>` : ""}
      <div class="svq-nav" style="justify-content:flex-end">
        <button class="svq-btn svq-btn-primary" onClick=${() => setPhase("questions")}>${t("Start")}</button>
      </div>
    </div></div>`;
  }

  const pct = visibleSteps.length ? Math.round(((curStepPos + 1) / visibleSteps.length) * 100) : 100;
  const isLast = curStepPos >= visibleSteps.length - 1;
  return html`<div class="svq">${style}<div class="svq-card">
    ${!config.is_open ? html`<div class="svq-banner">${t("Preview — responses won’t be saved.")}</div>` : ""}
    ${timed ? html`<div class=${"svq-timer" + (secondsLeft <= 60 ? " low" : "")}>${t("Time left: {time}", { time: clock(secondsLeft) })}</div>` : ""}
    ${config.show_progress && visibleSteps.length > 1 ? html`<div class="svq-progress"><span style=${"width:" + pct + "%"}></span></div>` : ""}
    ${curItems.map(renderQuestion)}
    <div class="svq-nav">
      <button class="svq-btn" onClick=${goPrev} disabled=${curStepPos === 0}>${t("Back")}</button>
      <button class="svq-btn svq-btn-primary" onClick=${goNext} disabled=${submitting} aria-busy=${submitting}>
        ${submitting ? t("Submitting…") : isLast ? t("Submit") : t("Next")}
      </button>
    </div>
  </div></div>`;
});


// SurveyResults — public/admin per-question results page. Same island toolkit as
// SurveyTaker; all visuals are plain SVG/divs (no chart lib). Props are the
// payload from Survey.results_data() (free text redacted when shared publicly).
const RESULTS_STYLES = `
.svr { color: var(--theme-text, #1a1a1a); }
.svr h1 { font-size: 24px; font-weight: 800; margin: 0 0 4px; }
.svr .svr-sub { opacity: .6; margin: 0 0 22px; font-size: 13px; }
.svr-card { background: var(--theme-surface,#fff); border:1px solid var(--theme-border,#e5e7eb);
  border-radius: var(--theme-border_radius,10px); padding: 20px 22px; margin-bottom: 16px; }
.svr-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 12px; margin-bottom: 22px; }
.svr-kpi { background: var(--theme-surface,#fff); border:1px solid var(--theme-border,#e5e7eb);
  border-radius: var(--theme-border_radius,10px); padding: 14px 16px; }
.svr-kpi .v { font-size: 26px; font-weight: 800; }
.svr-kpi .l { font-size: 12px; opacity: .6; text-transform: uppercase; letter-spacing: .04em; }
.svr-qh { display:flex; justify-content:space-between; align-items:baseline; gap:12px; margin-bottom:14px; }
.svr-qh .t { font-weight: 700; font-size: 15px; }
.svr-qh .m { font-size: 12px; opacity:.55; white-space:nowrap; }
.svr-row { display:flex; align-items:center; gap:10px; margin:7px 0; font-size:13px; }
.svr-row .lab { width: 38%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.svr-track { flex:1; background: var(--theme-border,#eef0f2); border-radius:6px; height:16px; overflow:hidden; }
.svr-fill { height:100%; background: var(--theme-primary,#111); border-radius:6px; }
.svr-row .n { width: 64px; text-align:right; opacity:.7; font-variant-numeric: tabular-nums; }
.svr-stats { display:flex; gap:20px; flex-wrap:wrap; }
.svr-stat .v { font-size:22px; font-weight:800; }
.svr-stat .l { font-size:11px; opacity:.55; text-transform:uppercase; }
.svr-nps-score { font-size:34px; font-weight:900; }
.svr-nps-bar { display:flex; height:22px; border-radius:6px; overflow:hidden; margin:12px 0 6px; }
.svr-nps-bar > div { display:flex; align-items:center; justify-content:center; color:#fff; font-size:11px; font-weight:700; }
.svr-nps-legend { display:flex; gap:16px; font-size:12px; opacity:.7; }
.svr-matrix { width:100%; border-collapse:collapse; font-size:13px; }
.svr-matrix th, .svr-matrix td { padding:7px 9px; text-align:center; border-bottom:1px solid var(--theme-border,#eee); }
.svr-matrix td:first-child, .svr-matrix th:first-child { text-align:left; font-weight:600; }
.svr-texts { max-height: 320px; overflow:auto; }
.svr-texts .a { padding:8px 10px; border:1px solid var(--theme-border,#eef0f2); border-radius:8px; margin-bottom:6px; font-size:13px; }
.svr-empty { opacity:.5; font-size:13px; padding: 8px 0; }
.svr-share { background:#eff6ff; border:1px solid #bfdbfe; color:#1e40af; border-radius:8px; padding:8px 12px; margin-bottom:16px; font-size:12px; }
`;

registry.component("SurveyResults", function (data) {
  const { html } = window.fullfinity;
  const kpis = data.kpis || {};
  const funnel = data.funnel || [];
  const questions = data.questions || [];
  const pct = (n, d) => (d ? Math.round((n / d) * 100) : 0);

  function bars(options, total) {
    if (!options.length) return html`<div class="svr-empty">${t("No options.")}</div>`;
    const max = Math.max(1, ...options.map((o) => o.count));
    return html`<div>${options.map((o) => html`<div class="svr-row">
      <span class="lab" title=${o.label}>${o.label}</span>
      <span class="svr-track"><span class="svr-fill" style=${"width:" + pct(o.count, max) + "%"}></span></span>
      <span class="n">${o.count}${o.pct != null ? " · " + o.pct + "%" : ""}</span>
    </div>`)}</div>`;
  }

  function renderKind(q) {
    const d = q.data || {};
    if (q.kind === "bar") return bars(d.options || []);
    if (q.kind === "nps") {
      const tot = d.total || 0;
      const seg = (n, color, label) => n ? html`<div style=${"width:" + pct(n, tot) + "%;background:" + color}>${pct(n, tot)}%</div>` : "";
      return html`<div>
        <div class="svr-nps-score">${d.score > 0 ? "+" : ""}${d.score}</div>
        <div class="svr-sub" style="margin:0">${tPlural("NPS score · {count} response", "NPS score · {count} responses", tot)}</div>
        <div class="svr-nps-bar">
          ${seg(d.detractors, "#dc2626")}${seg(d.passives, "#f59e0b")}${seg(d.promoters, "#16a34a")}
        </div>
        <div class="svr-nps-legend">
          <span>${t("🔴 Detractors {count}", { count: d.detractors })}</span><span>${t("🟡 Passives {count}", { count: d.passives })}</span><span>${t("🟢 Promoters {count}", { count: d.promoters })}</span>
        </div>
      </div>`;
    }
    if (q.kind === "scale") {
      const opts = (d.distribution || []).map((x) => ({ label: String(x.value), count: x.count }));
      return html`<div>
        <div class="svr-stats" style="margin-bottom:10px"><div class="svr-stat"><div class="v">${d.avg}</div><div class="l">${t("Average ({min}–{max})", { min: d.min, max: d.max })}</div></div></div>
        ${bars(opts)}
      </div>`;
    }
    if (q.kind === "stat") {
      const tiles = d.count !== undefined && d.avg !== undefined && d.min !== undefined
        ? [[t("Average"), d.avg], [t("Min"), d.min], [t("Max"), d.max], [t("Median"), d.median], [t("Responses"), d.count]]
        : [[(d.label || t("Count")), d.count]];
      return html`<div class="svr-stats">${tiles.map(([l, v]) => html`<div class="svr-stat"><div class="v">${v}</div><div class="l">${l}</div></div>`)}</div>`;
    }
    if (q.kind === "matrix") {
      const cols = d.columns || [];
      const max = Math.max(1, ...(d.rows || []).flatMap((r) => r.cells));
      return html`<table class="svr-matrix"><thead><tr><th></th>${cols.map((c) => html`<th>${c}</th>`)}</tr></thead>
        <tbody>${(d.rows || []).map((r) => html`<tr><td>${r.label}</td>
          ${r.cells.map((n) => html`<td style=${"background:rgba(17,17,17," + (0.06 + 0.5 * (n / max)) + ");color:" + (n / max > 0.6 ? "#fff" : "inherit")}>${n}</td>`)}
        </tr>`)}</tbody></table>`;
    }
    if (q.kind === "ranking") {
      const opts = (d.options || []).filter((o) => o.avg_rank != null);
      if (!opts.length) return html`<div class="svr-empty">${t("No rankings yet.")}</div>`;
      const max = Math.max(...opts.map((o) => o.avg_rank));
      return html`<div>${opts.map((o) => html`<div class="svr-row">
        <span class="lab" title=${o.label}>${o.label}</span>
        <span class="svr-track"><span class="svr-fill" style=${"width:" + pct(o.avg_rank, max) + "%"}></span></span>
        <span class="n">#${o.avg_rank}</span></div>`)}</div>`;
    }
    if (q.kind === "list") {
      if (d.redacted) return html`<div class="svr-empty">${tPlural("{count} text response (hidden on the public page).", "{count} text responses (hidden on the public page).", d.total)}</div>`;
      if (!d.answers || !d.answers.length) return html`<div class="svr-empty">${t("No answers yet.")}</div>`;
      return html`<div class="svr-texts">${d.answers.map((answer) => html`<div class="a">${answer}</div>`)}
        ${d.total > d.answers.length ? html`<div class="svr-empty">${t("…and {count} more", { count: d.total - d.answers.length })}</div>` : ""}</div>`;
    }
    return html`<div class="svr-empty">${t("No data.")}</div>`;
  }

  const maxFunnel = Math.max(1, ...funnel.map((f) => f.answered));

  return html`<div class="svr"><style>${RESULTS_STYLES}</style>
    <h1>${data.title}</h1>
    <p class="svr-sub">${t("Results")}</p>
    <div class="svr-kpis">
      <div class="svr-kpi"><div class="v">${kpis.responses || 0}</div><div class="l">${t("Responses")}</div></div>
      <div class="svr-kpi"><div class="v">${kpis.completed || 0}</div><div class="l">${t("Completed")}</div></div>
      <div class="svr-kpi"><div class="v">${Math.round(kpis.completion_rate || 0)}%</div><div class="l">${t("Completion")}</div></div>
      ${kpis.is_quiz ? html`<div class="svr-kpi"><div class="v">${Math.round(kpis.avg_score || 0)}%</div><div class="l">${t("Avg score")}</div></div>
        <div class="svr-kpi"><div class="v">${Math.round(kpis.pass_rate || 0)}%</div><div class="l">${t("Pass rate")}</div></div>` : ""}
    </div>

    ${!kpis.responses ? html`<div class="svr-card svr-empty">${t("No responses yet — results will appear here once people start answering.")}</div>` : ""}

    ${funnel.length > 1 && kpis.responses ? html`<div class="svr-card">
      <div class="svr-qh"><span class="t">${t("Drop-off")}</span><span class="m">${t("answers per question")}</span></div>
      ${funnel.map((f) => html`<div class="svr-row">
        <span class="lab" title=${f.title}>${f.title}</span>
        <span class="svr-track"><span class="svr-fill" style=${"width:" + pct(f.answered, maxFunnel) + "%"}></span></span>
        <span class="n">${f.answered}</span></div>`)}
    </div>` : ""}

    ${questions.map((q) => html`<div class="svr-card" key=${q.id}>
      <div class="svr-qh"><span class="t">${q.title}</span><span class="m">${q.skipped ? t("{answered} answered · {skipped} skipped", { answered: q.answered, skipped: q.skipped }) : t("{answered} answered", { answered: q.answered })}</span></div>
      ${renderKind(q)}
    </div>`)}
  </div>`;
});
