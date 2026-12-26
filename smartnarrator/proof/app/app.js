/* SmartNarrator proof studio */
(() => {
  const EMO_LABELS = [
    "happy",
    "angry",
    "sad",
    "afraid",
    "disgusted",
    "melancholic",
    "surprised",
    "calm",
  ];

  const EMO_PRESETS = {
    calm: [0, 0, 0, 0, 0, 0, 0, 0.9],
    warm: [0.25, 0, 0, 0, 0, 0, 0, 0.55],
    sad: [0, 0, 0.7, 0, 0, 0.25, 0, 0],
    angry: [0, 0.85, 0, 0, 0.1, 0, 0, 0],
    afraid: [0, 0, 0, 0.75, 0, 0.15, 0.1, 0],
    surprised: [0.15, 0, 0, 0.1, 0, 0, 0.75, 0],
  };

  const DEFAULT_MOOD_BUCKETS = [
    "neutral",
    "calm",
    "tense",
    "angry",
    "whisper",
    "amused",
    "urgent",
    "sad",
  ];

  const state = {
    job: null,
    beats: [],
    cast: [],
    voices: { profiles: [], references: [] },
    index: 0,
    onlyUnproofed: false,
    beatFilter: "all",
    dirAudit: null,
    bannerDismissedId: null,
    auditPollTick: 0,
    attribFilter: "todo",
    attribSel: new Set(),
    busy: false,
    busyTimer: null,
    busyStarted: 0,
    tab: "proof",
    syncingDelivery: false,
    suppressAutosave: false,
    autosaveTimer: null,
    autosaveSeq: 0,
    scriptText: "",
    scriptFilename: "script.txt",
    dryIndex: 0,
    dryPlaying: false,
    dryPaused: false,
    projects: [],
    showArchived: false,
    runIndex: {},
    activeJob: null,
    workDir: "",
    taskTimer: null,
    taskSeenId: null,
    taskSeenStatus: null,
    dirResult: null,
  };

  const $ = (id) => document.getElementById(id);
  const player = $("player");
  const dryPlayer = $("dryPlayer");

  function setFinishStatus(msg) {
    const el = $("finishStatus");
    if (el) el.textContent = msg || "";
  }

  // Line icons (24x24, stroke = currentColor) for [data-icon] buttons; the title is the label.
  const ICONS = {
    scissors: '<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4 8.12 15.88M14.47 14.48 20 20M8.12 8.12 12 12"/>',
    merge: '<path d="m7 4 5 5 5-5M7 20l5-5 5 5M4 12h16"/>',
    braces: '<path d="M8 3H7a2 2 0 0 0-2 2v5a2 2 0 0 1-2 2 2 2 0 0 1 2 2v5a2 2 0 0 0 2 2h1M16 21h1a2 2 0 0 0 2-2v-5a2 2 0 0 1 2-2 2 2 0 0 1-2-2V5a2 2 0 0 0-2-2h-1"/>',
    sparkles: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 15l.7 2.3L22 18l-2.3.7L19 21l-.7-2.3L16 18l2.3-.7z"/>',
    message: '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/><path d="M8.5 12h.01M12 12h.01M15.5 12h.01"/>',
    mic: '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M19 10v1a7 7 0 0 1-14 0v-1M12 18v4M8 22h8"/>',
    stop: '<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    eraser: '<path d="m7 21-4.3-4.3a2.4 2.4 0 0 1 0-3.4l9.6-9.6a2.4 2.4 0 0 1 3.4 0l5.6 5.6a2.4 2.4 0 0 1 0 3.4L13 21M22 21H7M5 11l9 9"/>',
    "chevron-left": '<path d="m15 18-6-6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    clapper: '<path d="M4 11v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8z"/><path d="m4 11-.9-2.7a2 2 0 0 1 1.3-2.5L17 2.1a2 2 0 0 1 2.5 1.3L20.3 6 4 11zM8.3 4.7l3 3.6M14 3l3 3.6"/>',
    "list-checks": '<path d="m3 7 2 2 4-4M3 17l2 2 4-4M13 6h8M13 12h8M13 18h8"/>',
    eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    wand: '<path d="m3 21 12-12M14 4l1-2 1 2 2 1-2 1-1 2-1-2-2-1zM19 11l.6-1.4L21 9l-1.4-.6L19 7l-.6 1.4L17 9l1.4.6z"/>',
    save: '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8M7 3v5h8"/>',
    refresh: '<path d="M21 12a9 9 0 0 0-15.5-6.2L3 8M3 3v5h5M3 12a9 9 0 0 0 15.5 6.2L21 16M21 21v-5h-5"/>',
    rotate: '<path d="M3 12a9 9 0 1 0 2.6-6.4L3 8M3 3v5h5"/>',
    play: '<path d="M7 4v16l13-8z" fill="currentColor"/>',
    pause: '<rect x="6" y="4" width="4" height="16" rx="1" fill="currentColor"/><rect x="14" y="4" width="4" height="16" rx="1" fill="currentColor"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    wind: '<path d="M12.8 19.6A2 2 0 1 0 14 16H2M17.5 8a2.5 2.5 0 1 1 2 4H2M9.8 4.4A2 2 0 1 1 11 8H2"/>',
  };

  function setIcon(el, name) {
    el.dataset.icon = name;
    const svg = `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;
    const old = el.querySelector(":scope > svg.icon");
    if (old) old.outerHTML = svg;
    else el.insertAdjacentHTML("afterbegin", svg);
    if (!el.textContent.trim() && el.title) el.setAttribute("aria-label", el.title);
  }

  for (const el of document.querySelectorAll("[data-icon]")) setIcon(el, el.dataset.icon);

  for (const fold of document.querySelectorAll("details.fold")) {
    const key = `sn.fold.${fold.id}`;
    fold.open = localStorage.getItem(key) === "1";
    fold.addEventListener("toggle", () => localStorage.setItem(key, fold.open ? "1" : "0"));
  }

  function setStatus(msg) {
    $("statusMsg").textContent = msg || "";
    $("statusMsg").title = msg || "";
    if (state.tab === "finishing") setFinishStatus(msg);
    if (state.tab === "voices") $("voicesStatus").textContent = msg || "";
  }

  function formatElapsed(ms) {
    const sec = Math.floor(ms / 1000);
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function showBusy(title, detail) {
    const modal = $("busyModal");
    $("busyTitle").textContent = title || "Working…";
    $("busyDetail").textContent =
      detail || "Please wait — the UI will unlock when this finishes.";
    $("busyElapsed").textContent = "0:00";
    modal.hidden = false;
    document.body.classList.add("is-busy");
    document.body.setAttribute("aria-busy", "true");
    state.busyStarted = Date.now();
    if (state.busyTimer) clearInterval(state.busyTimer);
    state.busyTimer = setInterval(() => {
      $("busyElapsed").textContent = formatElapsed(Date.now() - state.busyStarted);
    }, 250);
  }

  function hideBusy() {
    $("busyModal").hidden = true;
    document.body.classList.remove("is-busy");
    document.body.removeAttribute("aria-busy");
    if (state.busyTimer) {
      clearInterval(state.busyTimer);
      state.busyTimer = null;
    }
  }

  function paintBusy() {
    return new Promise((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    });
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || res.statusText);
    }
    return data;
  }

  function formatDurationShort(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return rem ? `${m}m ${rem}s` : `${m}m`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
  }

  function formatEta(sec) {
    if (sec === null || sec === undefined) return "";
    const s = Math.max(1, Math.round(Number(sec)));
    if (s < 60) return `~${s}s left`;
    const m = Math.round(s / 60);
    if (m < 60) return `~${m} min left`;
    const h = Math.floor(m / 60);
    return `~${h}h ${m % 60}m left`;
  }

  function auditBeatInfo(beatId) {
    const entry = state.dirAudit?.beats?.[beatId];
    if (!entry || entry.error || entry.dismissed) {
      return { entry: entry || null, hasSpeakerDiff: false, hasAnyDiff: false };
    }
    const diffs = entry.diffs || {};
    const hasAnyDiff = Object.keys(diffs).some((k) => k !== "no_proposal");
    return { entry, hasSpeakerDiff: Boolean(diffs.speaker), hasAnyDiff };
  }

  function visibleBeats() {
    if (state.beatFilter === "unproofed" || state.onlyUnproofed) {
      return state.beats.filter((b) => !b.empty && !b.proof_ok);
    }
    if (state.beatFilter === "dir_speaker") {
      return state.beats.filter((b) => auditBeatInfo(b.id).hasSpeakerDiff);
    }
    if (state.beatFilter === "dir_any") {
      return state.beats.filter((b) => auditBeatInfo(b.id).hasAnyDiff);
    }
    return state.beats;
  }

  function currentBeat() {
    const vis = visibleBeats();
    if (!vis.length) return state.beats[state.index] || null;
    return vis[Math.min(state.index, vis.length - 1)] || null;
  }

  function findGlobalIndex(beatId) {
    return state.beats.findIndex((b) => b.id === beatId);
  }

  function updateProgress() {
    const need = state.beats.filter((b) => !b.empty);
    const ok = need.filter((b) => b.proof_ok).length;
    $("progressLabel").textContent = `${ok} / ${need.length} proofed`;
    $("progressBar").style.width = need.length ? `${(100 * ok) / need.length}%` : "0%";
    $("btnFinish").disabled = !(need.length && ok === need.length);
  }

  function setTab(name) {
    state.tab = name;
    $("viewProjects").hidden = name !== "projects";
    $("viewProof").hidden = name !== "proof";
    $("viewAttrib").hidden = name !== "attrib";
    $("viewVoices").hidden = name !== "voices";
    $("viewFinishing").hidden = name !== "finishing";
    $("viewPipeline").hidden = name !== "pipeline";
    for (const [id, tab] of [
      ["tabProjects", "projects"],
      ["tabProof", "proof"],
      ["tabAttrib", "attrib"],
      ["tabVoices", "voices"],
      ["tabFinishing", "finishing"],
      ["tabPipeline", "pipeline"],
    ]) {
      const on = name === tab;
      $(id).classList.toggle("active", on);
      $(id).setAttribute("aria-selected", on ? "true" : "false");
    }
    if (name === "finishing") updateFinishingPanel();
    if (name === "attrib") renderAttrib();
    if (name !== "finishing") stopDryRun({ keepIndex: true });
    if (name === "projects") {
      loadProjects().catch((err) => setPipelineStatus(String(err.message || err)));
      loadRecentRuns().catch(() => {});
    }
    if (name === "pipeline") loadRuns().catch(() => {});
  }

  function speakableBeats() {
    return state.beats.filter((b) => !b.empty);
  }

  function dryRunBeats() {
    return speakableBeats().filter((b) => b.has_audio);
  }

  function updateFinishingPanel() {
    const need = speakableBeats();
    const ok = need.filter((b) => b.proof_ok).length;
    const withAudio = need.filter((b) => b.has_audio).length;
    const ready = need.length > 0 && ok === need.length;
    $("finishInspectLabel").textContent = `${ok} / ${need.length} Mark OK`;
    $("finishAudioLabel").textContent = `${withAudio} / ${need.length} beats with audio`;
    $("btnBuildAudio").disabled = !ready;
    $("buildAudioStatus").textContent = ready
      ? "Ready to build audio."
      : need.length
        ? `${need.length - ok} beat(s) still need Mark OK on the Proof tab.`
        : "No speakable beats.";
    const dry = dryRunBeats();
    if (dry.length && state.dryIndex >= dry.length) state.dryIndex = 0;
    paintDryNow();
  }

  function paintDryNow() {
    const dry = dryRunBeats();
    const beat = dry[state.dryIndex];
    if (!beat) {
      $("dryNowMeta").textContent = "";
      $("dryNowPlaying").textContent = dry.length
        ? "—"
        : "No beat audio yet — Build Audio first.";
      return;
    }
    const speaker =
      beat.speaker?.canonical_name || beat.speaker_label || beat.beat_type || "?";
    $("dryNowMeta").textContent = `#${state.dryIndex + 1} / ${dry.length} · ${speaker}`;
    // The whole beat, never truncated.
    $("dryNowPlaying").textContent = (beat.tts_ready_text || beat.raw_text || "").trim();
  }

  function refOptions(selectedPath, placeholder = "— choose reference —", slotSlug = "") {
    const refs = state.voices.references || [];
    const norm = (p) => (p || "").replace(/\\/g, "/").toLowerCase();
    const sel = norm(selectedPath);
    const groups = [
      [`This slot · voices/${slotSlug || "?"}/`, (r) => slotSlug && r.slot === slotSlug],
      ["Other cast slots", (r) => r.slot && r.slot !== slotSlug],
      ["Library clips · voices/*.wav", (r) => !r.slot && !r.label.startsWith("indextts/")],
      ["IndexTTS examples", (r) => !r.slot && r.label.startsWith("indextts/")],
    ];
    let html = `<option value="">${escapeHtml(placeholder)}</option>`;
    for (const [label, test] of groups) {
      const items = refs.filter(test);
      if (!items.length) continue;
      html += `<optgroup label="${escapeAttr(label)}">`;
      for (const r of items) {
        const rNorm = norm(r.path);
        const selected =
          sel && (rNorm === sel || (!sel.includes("/") && rNorm.endsWith("/" + sel)))
            ? " selected"
            : "";
        const text = slotSlug && r.slot === slotSlug ? r.label.slice(slotSlug.length + 1) : r.label;
        html += `<option value="${escapeAttr(r.path)}"${selected}>${escapeHtml(text)}</option>`;
      }
      html += "</optgroup>";
    }
    if (selectedPath && !refs.some((r) => norm(r.path) === sel)) {
      html += `<option value="${escapeAttr(selectedPath)}" selected>${escapeHtml(
        selectedPath.split(/[/\\]/).pop()
      )} (current)</option>`;
    }
    return html;
  }

  function moodBankControls(c) {
    const buckets = c.mood_buckets || state.voices.mood_buckets || DEFAULT_MOOD_BUCKETS;
    const explicit = c.explicit_reference_bank || {};
    const discovered = c.discovered_reference_bank || {};
    const merged = c.reference_bank || {};
    const count = Object.keys(merged).length;
    const slug = c.slot?.slug || "";
    const rows = buckets
      .map((mood) => {
        const expVal = explicit[mood] || "";
        const discVal = discovered[mood] || "";
        const autoLabel = discVal
          ? `auto: ${discVal.split(/[/\\]/).slice(-2).join("/")}`
          : "— falls back to neutral / primary —";
        return `<div class="mood-slot">
          <label>${escapeHtml(mood)}${discVal && !expVal ? ' <span class="sub">(auto)</span>' : ""}
            <div class="ref-row">
              <select data-mood-ref="${escapeAttr(mood)}">${refOptions(expVal, autoLabel, slug)}</select>
              <button type="button" class="icon-btn" data-act="audition-mood" data-mood="${escapeAttr(
                mood
              )}" data-disc="${escapeAttr(discVal)}" title="Play raw ${escapeAttr(mood)} clip">▶</button>
            </div>
          </label>
        </div>`;
      })
      .join("");
    return `<details class="mood-bank">
      <summary>Mood clips (${count} of ${buckets.length} set)</summary>
      <p class="hint">Optional. Drop WAVs at <code>voices/${escapeHtml(slug)}/&lt;mood&gt;.wav</code> (picked up automatically) or assign them here. Beats route to the clip for their mood; unset moods use <code>neutral.wav</code> / the primary clip.</p>
      <div class="mood-bank-grid">${rows}</div>
    </details>`;
  }

  const STAGES = {
    needs_spec: { n: 1, label: "Needs casting spec" },
    spec_ready: { n: 2, label: "Spec ready · render takes" },
    takes_ready: { n: 3, label: "Takes ready · choose one" },
    voice_chosen: { n: 4, label: "Voice chosen" },
  };

  function stageChip(slot) {
    const st = STAGES[slot?.stage] || STAGES.needs_spec;
    return `<span class="stage-chip stage-${escapeAttr(slot?.stage || "needs_spec")}">${
      slot?.stage === "voice_chosen" ? "✓" : st.n
    } · ${escapeHtml(st.label)}</span>`;
  }

  function castSlots() {
    return state.cast.filter((c) => c.slot?.is_slot !== false);
  }

  function sharedGpu() {
    const e = state.voices.engines;
    return !e || (!e.voicedesign?.endpoint && !e.tts?.remote);
  }

  function renderEngines() {
    const e = state.voices.engines;
    if (!e) {
      $("engineInfo").textContent = "";
      return;
    }
    const where = (endpoint, remote, local) =>
      !endpoint ? local : `${remote ? "remote server" : "local server"} ${endpoint}`;
    const fmtLlm = (info) => {
      if (!info) return "";
      const eps = info.endpoints || [];
      const host = eps.length > 1 ? `${eps[0]} (+${eps.length - 1} more)` : eps[0] || "";
      return `${info.model}${host ? ` @ ${host}` : ""}`;
    };
    const castLlm = fmtLlm(e.llm?.casting);
    const dirLlm = fmtLlm(e.llm?.director);
    const showDir = dirLlm && dirLlm !== castLlm;
    $("engineInfo").innerHTML = `
      <span><strong>Speech (IndexTTS):</strong> ${escapeHtml(
        e.tts.endpoint ? where(e.tts.endpoint, e.tts.remote, "") : `${e.tts.engine} engine (no server)`
      )}${e.tts.upload ? " · audio sent over the network" : ""}</span>
      <span><strong>Takes (VoiceDesign):</strong> ${escapeHtml(
        where(e.voicedesign.endpoint, e.voicedesign.remote, "this computer (vendor/qwen-tts)")
      )}</span>
      ${castLlm ? `<span><strong>Casting LLM:</strong> ${escapeHtml(castLlm)}</span>` : ""}
      ${showDir ? `<span><strong>Director LLM:</strong> ${escapeHtml(dirLlm)}</span>` : ""}
      <span class="sub">Change in config.yaml (<code>llm</code>, <code>director</code>, <code>casting</code>, <code>tts.endpoint</code>, <code>voicedesign.endpoint</code>) or <code>make config</code>.</span>`;
  }

  function renderCastOverview() {
    renderEngines();
    const slots = castSlots();
    const chosen = slots.filter((c) => c.slot?.stage === "voice_chosen").length;
    const locked = slots.filter((c) => c.slot?.locked).length;
    $("castSummary").textContent = slots.length
      ? `${chosen}/${slots.length} slots have a cast voice${locked ? ` · ${locked} locked` : ""}`
      : "No cast slots yet — run Resume analysis first.";
    $("castOverview").innerHTML = slots
      .map(
        (c) => `<button type="button" class="slot-chip" data-jump="${escapeAttr(c.entity_key)}">
          <strong>${escapeHtml(c.canonical_name)}</strong>
          <span class="sub">${escapeHtml(c.slot?.slot_type || "")} · ${c.beat_count || 0} beats${
          c.slot?.locked ? " · 🔒" : ""
        }</span>
          ${stageChip(c.slot)}
        </button>`
      )
      .join("");
  }

  function wordCount(text) {
    return (String(text || "").match(/[A-Za-z0-9'’]+/g) || []).length;
  }

  function specSection(c) {
    const cast = c.casting;
    const locked = Boolean(c.slot?.locked);
    if (!cast || !cast.spec || !Object.keys(cast.spec).length) {
      return `<section class="vstep">
        <h4><span class="vstep-n">1</span> Casting spec</h4>
        <p class="hint">The LLM reads this character's lines and narration (casting model from <code>casting.model_name</code>) and writes an acoustic spec: age, timbre, accent, pace, a VoiceDesign prompt and a sample line. Saved to <code>voices/${escapeHtml(
          c.slot?.slug || "?"
        )}/casting.json</code>.</p>
        <div class="row"><button type="button" class="primary" data-act="compile"${
          locked ? " disabled" : ""
        }>Compile casting spec</button></div>
      </section>`;
    }
    const spec = cast.spec;
    const facts = [
      ["Age / gender", spec.age_gender],
      ["Pitch / timbre", spec.pitch_timbre],
      ["Accent / diction", spec.accent_diction],
      ["Pace / cadence", spec.pace_cadence],
    ]
      .filter(([, v]) => v)
      .map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`)
      .join("");
    const val = cast.validation || {};
    const issues = [
      ...(val.errors || []).map((e) => `<li class="err">${escapeHtml(e)}</li>`),
      ...(val.warnings || []).map((w) => `<li class="warn">${escapeHtml(w)}</li>`),
    ].join("");
    const ev = cast.evidence || {};
    const evLines = [...(ev.sample_dialogue_lines || []), ...(ev.narration_mentions || [])];
    const words = wordCount(spec.sample_line);
    const when = cast.edited_at ? `edited ${fmtWhen(cast.edited_at)}` : `compiled ${fmtWhen(cast.compiled_at)}`;
    return `<section class="vstep">
      <h4><span class="vstep-n">1</span> Casting spec <span class="sub">${escapeHtml(cast.model || "")} · ${escapeHtml(
        when
      )}</span></h4>
      <dl class="spec-facts">${facts}</dl>
      ${spec.rationale ? `<p class="hint spec-why">${escapeHtml(spec.rationale)}</p>` : ""}
      ${issues ? `<ul class="spec-issues">${issues}</ul>` : ""}
      <label>VoiceDesign prompt
        <textarea data-spec="voice_design_prompt" rows="3"${locked ? " disabled" : ""}>${escapeHtml(
          spec.voice_design_prompt || ""
        )}</textarea>
      </label>
      <label>Sample line <span class="sub" data-words>${words} words ≈ ${(words / 2.6).toFixed(
        0
      )} s spoken · aim for 10–15 s takes</span>
        <textarea data-spec="sample_line" rows="2"${locked ? " disabled" : ""}>${escapeHtml(
          spec.sample_line || ""
        )}</textarea>
      </label>
      <label>Emotional baseline
        <input type="text" data-spec="emotional_baseline" value="${escapeAttr(
          spec.emotional_baseline || ""
        )}"${locked ? " disabled" : ""} />
      </label>
      <div class="row">
        <button type="button" data-act="save-spec"${locked ? " disabled" : ""}>Save spec</button>
        <button type="button" data-act="compile"${locked ? " disabled" : ""} title="Ask the casting LLM again (replaces hand edits)">Recompile with LLM</button>
      </div>
      ${
        evLines.length
          ? `<details class="evidence"><summary>Evidence the casting model saw (${evLines.length} lines)</summary><ul>${evLines
              .map((l) => `<li>${escapeHtml(l)}</li>`)
              .join("")}</ul></details>`
          : ""
      }
    </section>`;
  }

  function takesSection(c) {
    const cast = c.casting;
    const locked = Boolean(c.slot?.locked);
    const hasSpec = Boolean(cast?.spec && cast.spec.voice_design_prompt);
    const takes = cast?.takes || [];
    const rows = takes
      .map((t) => {
        const secs = t.duration_ms ? `${(t.duration_ms / 1000).toFixed(1)} s` : "";
        if (!t.ok) {
          return `<li class="take take-failed"><span>take ${escapeHtml(String(t.take))}</span>
            <span class="run-error">${escapeHtml(t.error || "failed")}</span></li>`;
        }
        return `<li class="take${t.is_current ? " current" : ""}">
          <button type="button" class="icon-btn" data-act="audition-take" data-path="${escapeAttr(
            t.path
          )}" title="Play take ${escapeAttr(String(t.take))}">▶</button>
          <span>take ${escapeHtml(String(t.take))}</span>
          <span class="sub">${escapeHtml(secs)} · seed ${escapeHtml(String(t.seed ?? "?"))}</span>
          ${t.warning ? `<span class="take-warn" title="${escapeAttr(t.warning)}">⚠ length</span>` : ""}
          ${
            t.is_current
              ? '<span class="stage-chip stage-voice_chosen">current voice</span>'
              : `<button type="button" data-act="choose-take" data-path="${escapeAttr(t.path)}"${
                  locked ? " disabled" : ""
                }>Use as voice</button>`
          }
        </li>`;
      })
      .join("");
    return `<section class="vstep">
      <h4><span class="vstep-n">2</span> Takes <span class="sub">Qwen3-TTS VoiceDesign${
        cast?.generated_at ? ` · ${escapeHtml(fmtWhen(cast.generated_at))}` : ""
      }</span></h4>
      ${
        rows
          ? `<ul class="take-list">${rows}</ul>`
          : `<p class="hint">${
              hasSpec
                ? "No takes yet. Rendering speaks the sample line in the designed voice, several times with different seeds."
                : "Compile a casting spec first."
            }</p>`
      }
      <p class="hint">“Use as voice” copies the take to <code>voices/${escapeHtml(
        c.slot?.slug || "?"
      )}/neutral.wav</code> (the previous one is kept in <code>candidates/</code>) and assigns it.${
        sharedGpu() ? " Rendering needs the GPU — stop the IndexTTS server first on ~12 GB cards." : ""
      }</p>
      <div class="row"><button type="button" data-act="regen-seed"${
        locked || !hasSpec ? " disabled" : ""
      }>${takes.length ? "Render 3 more takes" : "Render 3 takes"}</button></div>
    </section>`;
  }

  function voiceSection(c) {
    const slot = c.slot || {};
    const note = !c.reference_audio_path
      ? '<p class="hint warn">No voice assigned yet — choose a take above or pick a clip.</p>'
      : slot.primary_in_slot
        ? `<p class="hint">Using <code>${escapeHtml(slot.primary_label || "")}</code> from this slot's folder.</p>`
        : `<p class="hint warn">Using library clip <code>${escapeHtml(
            slot.primary_label || ""
          )}</code>, not this slot's cast voice. Choose a take above to switch.</p>`;
    return `<section class="vstep">
      <h4><span class="vstep-n">3</span> Voice &amp; mood clips</h4>
      ${note}
      <label>Primary reference clip
        <div class="ref-row">
          <select data-ref>${refOptions(c.reference_audio_path, "— choose reference —", slot.slug)}</select>
          <button type="button" class="icon-btn" data-act="audition-ref" title="Play primary reference clip">▶</button>
        </div>
      </label>
      ${moodBankControls(c)}
    </section>`;
  }

  function synthSection(c) {
    const params = c.engine_params || {};
    const pinnedEmo = Array.isArray(params.emo_vector);
    const buckets = c.mood_buckets || state.voices.mood_buckets || DEFAULT_MOOD_BUCKETS;
    const defaultPreviewMood = c.is_narrator ? "calm" : "neutral";
    const duration =
      params.duration_factor != null
        ? Number(params.duration_factor)
        : Number(c.speed) > 0
          ? 1 / Number(c.speed)
          : 1.08;
    const speed = duration > 0 ? 1 / duration : 1;
    return `<section class="vstep">
      <h4><span class="vstep-n">4</span> Preview &amp; synthesis <span class="sub">IndexTTS · ${escapeHtml(
        c.voice_engine || "—"
      )} · profile v${escapeHtml(String(c.voice_version ?? "?"))}</span></h4>
      <div class="preview-row">
        <label>Preview mood${pinnedEmo ? ' <span class="sub">(static vector pinned in Advanced)</span>' : ""}
          <select data-preview-mood>
            ${buckets
              .map(
                (m) =>
                  `<option value="${escapeAttr(m)}"${m === defaultPreviewMood ? " selected" : ""}>${escapeHtml(m)}</option>`
              )
              .join("")}
          </select>
        </label>
        <label>Preview line
          <input type="text" data-preview-text placeholder="${escapeAttr(
            c.casting?.spec?.sample_line || "How do we test it? I ask quietly…"
          )}" />
        </label>
      </div>
      <details class="mood-bank advanced">
        <summary>Advanced IndexTTS controls</summary>
        <label>Profile name
          <input type="text" data-name value="${escapeAttr(c.voice_name || c.canonical_name || "")}" />
        </label>
        <div class="param-grid">
          <label>Speaking rate (higher = faster)
            <input type="number" data-speed min="0.5" max="2" step="0.05" value="${speed.toFixed(2)}" />
          </label>
          <label>Duration factor (higher = slower)
            <input type="number" data-duration min="0.5" max="2" step="0.05" value="${duration.toFixed(2)}" />
          </label>
          <label>Emotion strength (emo alpha)
            <input type="number" data-emo-alpha min="0" max="1" step="0.05" value="${Number(
              params.emo_alpha ?? 0.6
            ).toFixed(2)}" />
          </label>
          <label>Lang
            <input type="text" data-lang value="${escapeAttr(params.lang || "EN")}" />
          </label>
          <label>Emotion baseline
            <select data-baseline>
              ${Object.keys(EMO_PRESETS)
                .map((k) => {
                  const selected = (c.emotion_baseline || "calm").toLowerCase() === k ? " selected" : "";
                  return `<option value="${k}"${selected}>${k}</option>`;
                })
                .join("")}
            </select>
          </label>
        </div>
        <label class="check">
          <input type="checkbox" data-pin-emo${pinnedEmo ? " checked" : ""} />
          Pin a static emotion vector (off = per-beat mood routing through the mood clips)
        </label>
        <div class="preset-row">
          ${Object.keys(EMO_PRESETS)
            .map((k) => `<button type="button" data-preset="${k}">${escapeHtml(k)}</button>`)
            .join("")}
        </div>
        <div class="emo-grid">${emoInputs(params)}</div>
        <p class="hint">IndexTTS has no pitch control — pitch comes from the reference clip.</p>
      </details>
      <div class="row">
        <button type="button" data-act="preview">Preview</button>
        <button type="button" data-act="save" class="primary">Save voice</button>
        <button type="button" data-act="resynth" title="Re-synthesize only this slot's stale beats">Re-synth ${escapeHtml(
          String(c.beat_count || 0)
        )} beats</button>
      </div>
    </section>`;
  }

  async function reloadVoices() {
    const voices = await api("/api/voices");
    state.cast = voices.cast || state.cast;
    state.voices = {
      profiles: voices.profiles || [],
      references: voices.references || [],
      mood_buckets: voices.mood_buckets || DEFAULT_MOOD_BUCKETS,
      banks: voices.banks || {},
      engines: voices.engines || null,
    };
    render();
  }

  async function castingAction(card, action, body = {}) {
    const entity = card.dataset.entity;
    const data = await api(`/api/cast/${encodeURIComponent(entity)}/${action}`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    await reloadVoices();
    return data;
  }

  function readSpecEdits(card) {
    const out = {};
    card.querySelectorAll("[data-spec]").forEach((el) => {
      out[el.dataset.spec] = el.value;
    });
    return out;
  }

  async function regenerateSeed(card) {
    const entity = card.dataset.entity;
    setStatus(`Rendering VoiceDesign takes for ${entity}…`);
    const data = await api(`/api/cast/${encodeURIComponent(entity)}/regenerate-seed`, {
      method: "POST",
      body: JSON.stringify({ takes: 3 }),
    });
    await reloadVoices();
    const slot = (data.slots || [])[0] || {};
    const promo = slot.promotion || {};
    setVoicesStatus(
      `Takes ready for ${entity}` +
        (promo.promoted ? " · take 1 became neutral.wav (slot had no voice)" : " · audition them and pick one")
    );
  }

  function emoInputs(params) {
    const vec = Array.isArray(params?.emo_vector)
      ? params.emo_vector
      : [0, 0, 0, 0, 0, 0, 0, 0.85];
    return EMO_LABELS.map(
      (label, i) => `<label>${escapeHtml(label)}
        <input type="number" min="0" max="1" step="0.05" data-emo="${i}" value="${Number(
          vec[i] ?? 0
        ).toFixed(2)}" />
      </label>`
    ).join("");
  }

  function applyPresetToCard(card, name) {
    const vec = EMO_PRESETS[name];
    if (!vec) return;
    card.querySelector("[data-baseline]").value = name;
    card.querySelectorAll("[data-emo]").forEach((el) => {
      el.value = Number(vec[Number(el.dataset.emo)] || 0).toFixed(2);
    });
    const pin = card.querySelector("[data-pin-emo]");
    if (pin) pin.checked = true;
    const alpha = card.querySelector("[data-emo-alpha]");
    if (Number(alpha.value) < 0.7) alpha.value = "0.85";
    if (name === "angry" || name === "surprised") {
      card.querySelector("[data-duration]").value = "0.85";
      card.querySelector("[data-speed]").value = "1.18";
    } else if (name === "sad" || name === "calm") {
      card.querySelector("[data-duration]").value = "1.25";
      card.querySelector("[data-speed]").value = "0.80";
    }
  }

  function renderCast() {
    renderCastOverview();
    const slots = castSlots();
    const others = state.cast.length - slots.length;
    $("castList").innerHTML =
      slots
        .map((c) => {
          const slot = c.slot || {};
          return `<div class="cast-card" id="cast-${escapeAttr(c.entity_key)}" data-entity="${escapeAttr(
            c.entity_key
          )}" data-narrator="${c.is_narrator ? "1" : "0"}">
          <header>
            <div>
              <strong>${escapeHtml(c.canonical_name)}</strong>
              <span class="slot-type ${escapeAttr(slot.slot_type || "")}">${escapeHtml(slot.slot_type || "")}</span>
              <div class="sub">voices/${escapeHtml(slot.slug || "?")}/ · ${c.beat_count || 0} beats · ${escapeHtml(
                c.entity_key
              )}</div>
            </div>
            <div class="card-head-right">
              ${stageChip(slot)}
              <label class="check lock-toggle" title="Locked slots are never recompiled, re-rendered or re-promoted by cast-voices">
                <input type="checkbox" data-act-lock${slot.locked ? " checked" : ""} /> 🔒 Lock
              </label>
            </div>
          </header>
          ${specSection(c)}
          ${takesSection(c)}
          ${voiceSection(c)}
          ${synthSection(c)}
        </div>`;
        })
        .join("") +
      (others > 0
        ? `<p class="hint cast-others">${others} other character(s) have no spoken lines and need no voice.</p>`
        : "");

    const sel = $("speakerSelect");
    const cur = currentBeat();
    sel.innerHTML = state.cast
      .map(
        (c) =>
          `<option value="${escapeAttr(c.entity_key)}">${escapeHtml(
            c.canonical_name
          )} (${escapeHtml(c.entity_key)})</option>`
      )
      .join("");
    if (cur?.speaker?.entity_key) sel.value = cur.speaker.entity_key;
  }

  function renderAuditSummary() {
    const el = $("dirAuditSummary");
    const btn = $("btnDirAuditStory");
    if (!el) return;
    const a = state.dirAudit;
    if (!a || !a.has_audit) {
      el.textContent = "No story-wide audit yet — use the audit button to check every dialogue beat in the background.";
      if (btn) btn.title = btn.ariaLabel = "Audit the whole story (background)";
      return;
    }
    const incomplete = a.audited + (a.skipped_no_quotes || 0) < a.total_dialogue;
    if (btn) btn.title = btn.ariaLabel = incomplete ? "Resume the story audit" : "Re-audit beats that errored";
    const parts = [`Audit: ${a.audited}/${a.total_dialogue} dialogue beats`];
    if (a.speaker_diffs) parts.push(`${a.speaker_diffs} speaker diff${a.speaker_diffs === 1 ? "" : "s"}`);
    if (a.any_diffs) parts.push(`${a.any_diffs} total diff${a.any_diffs === 1 ? "" : "s"}`);
    if (a.errors) parts.push(`${a.errors} failed`);
    el.innerHTML = `${escapeHtml(parts.join(" · "))}${
      a.speaker_diffs
        ? ' · <button type="button" class="dir-audit-link" id="btnFilterSpkDiffs">Show speaker diffs</button>'
        : ""
    }`;
    const link = $("btnFilterSpkDiffs");
    if (link) {
      link.onclick = () => {
        setBeatFilter("dir_speaker");
      };
    }
  }

  function setBeatFilter(mode) {
    state.beatFilter = mode;
    state.onlyUnproofed = mode === "unproofed";
    if ($("onlyUnproofed")) $("onlyUnproofed").checked = state.onlyUnproofed;
    if ($("beatFilter")) $("beatFilter").value = mode;
    state.index = 0;
    render();
  }

  function renderList() {
    const unproofedCount = state.beats.filter((b) => !b.empty && !b.proof_ok).length;
    const spkCount = state.dirAudit?.speaker_diffs || 0;
    const anyCount = state.dirAudit?.any_diffs || 0;
    const sel = $("beatFilter");
    if (sel) {
      const labels = {
        all: `All beats (${state.beats.length})`,
        unproofed: `Unproofed only (${unproofedCount})`,
        dir_speaker: `Director: speaker differs (${spkCount})`,
        dir_any: `Director: any difference (${anyCount})`,
      };
      for (const opt of sel.options) {
        if (labels[opt.value]) opt.textContent = labels[opt.value];
      }
      sel.value = state.beatFilter;
    }
    renderAuditSummary();

    const vis = visibleBeats();
    const cur = currentBeat();
    const list = $("beatList");
    list.innerHTML = vis
      .map((b, i) => {
        const text = (b.tts_ready_text || b.raw_text || "").replace(/\s+/g, " ").trim();
        const active = cur && b.id === cur.id ? "active" : "";
        const ok = b.proof_ok ? "ok" : "";
        const ai = auditBeatInfo(b.id);
        let badge = "";
        if (ai.hasSpeakerDiff) {
          const who = ai.entry?.diffs?.speaker?.director || "other";
          badge = `<span class="audit-flag audit-spk" title="Director suggests speaker: ${escapeAttr(
            who
          )}">⇄ spk</span>`;
        } else if (ai.hasAnyDiff) {
          badge = `<span class="audit-flag audit-tone" title="Director mood/delivery differs">⇄</span>`;
        }
        return `<li class="${active} ${ok}" data-id="${escapeAttr(b.id)}" data-vis="${i}">
          <span class="idx">${i + 1}</span>
          <span class="mark">${b.proof_ok ? "✓" : "·"}</span>
          <span class="preview">${escapeHtml(text.slice(0, 90) || "(empty)")}</span>
          ${badge}
        </li>`;
      })
      .join("");
    const activeLi = list.querySelector("li.active");
    if (activeLi) {
      activeLi.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }

  function fillSourceContext(beat) {
    const el = $("sourceContext");
    const before = beat.context_before || "";
    const focus = beat.context_focus || beat.raw_text || "";
    const after = beat.context_after || "";
    if (!before && !focus && !after) {
      el.textContent = beat.context || "(no source context)";
      return;
    }
    el.replaceChildren();
    if (before) el.appendChild(document.createTextNode(before));
    const mark = document.createElement("mark");
    mark.className = "ctx-focus";
    mark.textContent = focus || " ";
    el.appendChild(mark);
    if (after) el.appendChild(document.createTextNode(after));
  }

  function readDeliveryFromControls() {
    return {
      pace: $("delPace").value || "moderate",
      intensity: $("delIntensity").value || "medium",
      whisper: $("delWhisper").checked,
      shout: $("delShout").checked,
      hesitation: $("delHesitation").checked,
    };
  }

  // ---- Acting direction (performance note + stress marks + take) ----

  const STRESS_KINDS = {
    stress: "firm emphasis on a word",
    rise: "pitch lifts on the word (incredulous “me?”)",
    drop: "pitch falls on the word, with more energy (accusing “you”)",
    punch: "hard, forceful emphasis; next word pulled down (use “part” for one syllable)",
    drain: "energy and pitch run out across the span (defeat)",
    collapse: "a stronger drain, nearly fades out",
  };

  function addMarkRow(mark = {}) {
    const row = document.createElement("div");
    row.className = "act-mark";
    const kinds = Object.entries(STRESS_KINDS)
      .map(([k, h]) => `<option value="${k}" title="${escapeAttr(h)}"${k === (mark.kind || "stress") ? " selected" : ""}>${k}</option>`)
      .join("");
    row.innerHTML = `
      <select data-m="kind">${kinds}</select>
      <input type="text" data-m="span" placeholder="word or phrase" value="${escapeAttr(mark.span || "")}" />
      <input type="text" data-m="part" class="act-part" placeholder="syllable" title="Leading letters when only one syllable is stressed, e.g. def" value="${escapeAttr(mark.part || "")}" />
      <input type="number" data-m="occurrence" class="act-occ" min="1" step="1" title="Which occurrence of the span (1 = first)" value="${Number(mark.occurrence || 0) + 1}" />
      <button type="button" class="icon-btn" data-m="remove" title="Remove this mark" aria-label="Remove this mark">&times;</button>`;
    row.addEventListener("input", () => scheduleAutosave(700));
    row.addEventListener("change", () => scheduleAutosave(300));
    row.querySelector('[data-m="remove"]').onclick = () => {
      row.remove();
      scheduleAutosave(200);
    };
    $("actMarks").appendChild(row);
  }

  function writeActingControls(acting) {
    const a = acting || {};
    $("actNote").value = a.note || "";
    $("actMarks").innerHTML = "";
    for (const m of a.stress || []) addMarkRow(m);
    state.actTake = Number(a.take || 0);
    state.actCoached = Boolean(a.coached);
    state.actSource = a.source || "";
    $("actSourceRow").hidden = !state.actSource;
    $("actTakeNum").textContent = String(state.actTake + 1);
    $("actStatus").textContent = "";
  }

  function readActing() {
    const stress = [];
    for (const row of $("actMarks").querySelectorAll(".act-mark")) {
      const span = row.querySelector('[data-m="span"]').value.trim();
      if (!span) continue;
      const mark = { span, kind: row.querySelector('[data-m="kind"]').value };
      const part = row.querySelector('[data-m="part"]').value.trim();
      if (part) mark.part = part;
      const occ = Math.max(1, Number(row.querySelector('[data-m="occurrence"]').value || 1));
      if (occ > 1) mark.occurrence = occ - 1;
      stress.push(mark);
    }
    const note = $("actNote").value.trim();
    const out = note || stress.length || state.actSource ? { note, stress } : {};
    if (state.actSource) out.source = state.actSource;
    if (state.actTake) out.take = Number(state.actTake);
    if (state.actCoached) out.coached = true;
    return out;
  }

  async function askActingCoach() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    $("actStatus").textContent = "Asking the acting coach…";
    const data = await api(`/api/beats/${beat.id}/acting-suggest`, {
      method: "POST",
      body: JSON.stringify({ hint: $("dirNote").value || "" }),
    });
    state.suppressAutosave = true;
    writeActingControls({ ...(data.proposal || {}), take: state.actTake, coached: true });
    state.suppressAutosave = false;
    const dropped = data.dropped_marks?.length ? ` Ignored marks not found in the line: ${data.dropped_marks.join(", ")}.` : "";
    $("actStatus").textContent = data.proposal?.note || data.proposal?.stress?.length
      ? `${data.reading ? `Coach's reading: ${data.reading} ` : ""}${dropped} Edit if you like, then Re-synth.`.trim()
      : beat.beat_type === "narration"
        ? "The coach would read this narration plainly (calm and neutral)."
        : "The coach saw nothing in this line that needs special direction.";
    scheduleAutosave(100);
  }

  // Voice commands: record in the browser, send 24 kHz mono PCM16 WAV.
  async function startRecording(mode) {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
    });
    const recorder = new MediaRecorder(stream);
    const chunks = [];
    recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    recorder.start();
    const btn = $(mode === "talk" ? "btnActTalk" : "btnActSimulate");
    state.rec = { mode, stream, recorder, chunks, btn, title: btn.title };
    btn.classList.add("recording");
    btn.title = "Stop and send";
    setIcon(btn, "stop");
    $("actRecState").textContent = mode === "talk" ? "Listening: say what to change, then click stop…" : "Recording: read the line, then click stop…";
  }

  async function stopRecording() {
    const rec = state.rec;
    state.rec = null;
    rec.btn.classList.remove("recording");
    rec.btn.title = rec.title;
    setIcon(rec.btn, rec.mode === "talk" ? "message" : "mic");
    $("actRecState").textContent = "";
    const done = new Promise((resolve) => (rec.recorder.onstop = resolve));
    rec.recorder.stop();
    await done;
    rec.stream.getTracks().forEach((t) => t.stop());
    const blob = new Blob(rec.chunks, { type: rec.recorder.mimeType });
    return { mode: rec.mode, wavB64: await blobToWavB64(blob) };
  }

  async function blobToWavB64(blob, rate = 24000) {
    const ctx = new AudioContext();
    const decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
    ctx.close();
    const off = new OfflineAudioContext(1, Math.ceil(decoded.duration * rate), rate);
    const src = off.createBufferSource();
    src.buffer = decoded;
    src.connect(off.destination);
    src.start();
    const mono = (await off.startRendering()).getChannelData(0);
    const buf = new ArrayBuffer(44 + mono.length * 2);
    const v = new DataView(buf);
    const str = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
    str(0, "RIFF");
    v.setUint32(4, 36 + mono.length * 2, true);
    str(8, "WAVEfmt ");
    v.setUint32(16, 16, true);
    v.setUint16(20, 1, true);
    v.setUint16(22, 1, true);
    v.setUint32(24, rate, true);
    v.setUint32(28, rate * 2, true);
    v.setUint16(32, 2, true);
    v.setUint16(34, 16, true);
    str(36, "data");
    v.setUint32(40, mono.length * 2, true);
    for (let i = 0; i < mono.length; i++) {
      v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, mono[i])) * 0x7fff, true);
    }
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(bin);
  }

  async function toggleVoice(mode) {
    if (!state.rec) {
      if (state.busy) return;
      $("actTakes").hidden = true;
      await startRecording(mode);
      return;
    }
    const { mode: recMode, wavB64 } = await stopRecording();
    if (recMode === "talk") {
      await withBusy(() => talkToDirector(wavB64), {
        title: "The director is listening…",
        detail: "Transcribing your instruction, revising the direction, then re-synthesizing the line.",
      });
    } else {
      await withBusy(() => simulateReading(wavB64), {
        title: "Studying your read…",
        detail: "Measuring your pitch and timing, writing matching direction, then rendering two takes.",
      });
    }
  }

  async function talkToDirector(wavB64) {
    const beat = currentBeat();
    if (!beat) return;
    const data = await api(`/api/beats/${beat.id}/acting-voice`, {
      method: "POST",
      body: JSON.stringify({ audio_b64: wavB64 }),
    });
    state.suppressAutosave = true;
    writeActingControls({ ...(data.proposal || {}), take: state.actTake, coached: true });
    state.suppressAutosave = false;
    await savePatch({ quiet: true });
    const res = await api(`/api/beats/${beat.id}/resynth`, { method: "POST", body: "{}" });
    replaceBeat(res.beat);
    render();
    $("actStatus").textContent = `Heard: “${data.transcript}”. ${data.reading ? `Coach's reading: ${data.reading}` : ""}`.trim();
    player.play().catch(() => {});
  }

  async function simulateReading(wavB64) {
    const beat = currentBeat();
    if (!beat) return;
    const data = await api(`/api/beats/${beat.id}/acting-simulate`, {
      method: "POST",
      body: JSON.stringify({ audio_b64: wavB64 }),
    });
    const stamp = Date.now();
    const labels = { recording: "Your recording", acted: "Acted", yours: "Your read, in voice" };
    const rows = ["acted", "yours", "recording"].map((name) => {
      const take = data.takes?.[name];
      if (take?.error) {
        return `<div class="act-cand"><span>${labels[name]}</span><span class="hint">failed: ${escapeHtml(take.error)}</span><span></span></div>`;
      }
      const accept = name === "recording" ? "<span></span>"
        : `<button type="button" data-accept="${name}" title="Use this take for the line (approved) and keep its direction">Accept</button>`;
      return `<div class="act-cand"><span>${labels[name]}</span>
        <audio controls preload="auto" src="/api/beats/${beat.id}/takes/${name}.wav?t=${stamp}"></audio>${accept}</div>`;
    });
    const box = $("actTakes");
    box.innerHTML = rows.join("");
    box.hidden = false;
    for (const btn of box.querySelectorAll("[data-accept]")) {
      btn.onclick = () =>
        withBusy(() => acceptTake(beat.id, btn.dataset.accept), { title: "Accepting take…" });
    }
    const note = data.proposal?.note ? ` Derived note: ${data.proposal.note}` : "";
    $("actStatus").textContent = `What I heard: ${(data.cues || []).join("; ") || "an even read"}.${note}`;
    box.querySelector("audio")?.play().catch(() => {});
  }

  async function acceptTake(beatId, name) {
    const data = await api(`/api/beats/${beatId}/acting-accept`, {
      method: "POST",
      body: JSON.stringify({ take: name }),
    });
    replaceBeat(data.beat);
    render();
    $("actTakes").hidden = true;
    $("actStatus").textContent = name === "yours"
      ? "Accepted your read in the character's voice; the line is approved."
      : "Accepted the acted take; the line is approved and its direction updated.";
  }

  function writeDeliveryControls(delivery) {
    state.syncingDelivery = true;
    const d = delivery || {};
    $("delPace").value = d.pace || "moderate";
    $("delIntensity").value = d.intensity || "medium";
    $("delWhisper").checked = !!d.whisper;
    $("delShout").checked = !!d.shout;
    $("delHesitation").checked = !!d.hesitation;
    $("deliveryText").value = JSON.stringify(d, null, 2);
    state.syncingDelivery = false;
  }

  function syncDeliveryJsonFromControls() {
    if (state.syncingDelivery) return;
    const d = readDeliveryFromControls();
    state.syncingDelivery = true;
    $("deliveryText").value = JSON.stringify(d, null, 2);
    state.syncingDelivery = false;
  }

  function syncControlsFromDeliveryJson() {
    if (state.syncingDelivery) return;
    try {
      const d = JSON.parse($("deliveryText").value || "{}");
      writeDeliveryControls(d);
    } catch {
      /* keep controls until JSON is valid again */
    }
  }

  function fillInspector(beat) {
    if (!beat) {
      state.suppressAutosave = true;
      for (const id of ["beatType", "speakerChip", "moodChip", "lineText", "sourceContext"]) {
        $(id).textContent = "";
      }
      $("ttsText").value = "";
      $("moodInput").value = "";
      state.suppressAutosave = false;
      return;
    }
    if (state.dirResult && state.dirResult.beat_id !== beat.id) {
      state.dirResult = null;
      renderDirResult();
    }
    if (!state.dirResult) {
      const ai = auditBeatInfo(beat.id);
      if (ai.hasAnyDiff && ai.entry?.proposal) {
        state.dirResult = ai.entry;
        renderDirResult();
      }
    }
    state.suppressAutosave = true;
    $("beatType").textContent = beat.beat_type || "";
    $("speakerChip").textContent = beat.speaker?.canonical_name || beat.speaker_label || "?";
    $("moodChip").textContent = beat.tenor_mood_tone || "neutral";
    $("lineText").textContent = (beat.tts_ready_text || beat.raw_text || "").trim() || "(empty)";
    fillSourceContext(beat);
    $("ttsText").value = beat.tts_ready_text ?? beat.raw_text ?? "";
    $("moodInput").value = beat.tenor_mood_tone || "";
    writeDeliveryControls(beat.delivery_notes || {});
    writeActingControls(beat.acting || {});
    $("pauseAfter").value = String(beat.pause_after_ms ?? 0);
    if (beat.speaker?.entity_key) $("speakerSelect").value = beat.speaker.entity_key;
    const bust = beat.content_hash || Date.now();
    player.src = beat.has_audio ? `/api/beats/${beat.id}/audio?h=${encodeURIComponent(bust)}` : "";
    state.suppressAutosave = false;
  }

  // ---- Attribution review (bulk director + per-line verification) ----

  function attribEntries() {
    const a = state.dirAudit || {};
    const audit = a.beats || {};
    const reviewed = new Set(a.reviewed_ids || []);
    return state.beats
      .map((b, i) => ({ beat: b, n: i + 1 }))
      .filter((r) => r.beat.beat_type === "dialogue" && !r.beat.empty)
      .map((r) => ({ ...r, info: audit[r.beat.id] || null, reviewed: reviewed.has(r.beat.id) }));
  }

  function openDiffs(r) {
    if (!r.info || r.info.error || r.info.dismissed) return {};
    const d = r.info.diffs || {};
    return "no_proposal" in d ? {} : d;
  }

  function attribVisible(entries) {
    const f = state.attribFilter || "todo";
    return entries.filter((r) => {
      if (f === "todo") return !r.reviewed;
      if (f === "diff") return Object.keys(openDiffs(r)).length > 0;
      if (f === "speaker") return "speaker" in openDiffs(r);
      if (f === "applied") return Boolean(r.info?.applied);
      if (f === "reviewed") return r.reviewed;
      return true;
    });
  }

  function castOptions(selected) {
    const seen = new Set();
    return state.cast
      .filter((c) => c.entity_key && !seen.has(c.entity_key) && seen.add(c.entity_key))
      .map(
        (c) =>
          `<option value="${escapeAttr(c.entity_key)}"${c.entity_key === selected ? " selected" : ""}>${escapeHtml(
            c.canonical_name || c.entity_key
          )}</option>`
      )
      .join("");
  }

  function attribDirectorCell(r) {
    const info = r.info;
    if (!info) return '<span class="sub">not run yet</span>';
    if (info.error) {
      return info.no_quotes
        ? '<span class="sub">no quoted speech — nothing to attribute</span>'
        : `<span class="warn" title="${escapeAttr(info.error)}">director failed — re-run to retry</span>`;
    }
    const lead = (info.spans || []).find((s) => s.proposed)?.proposed || null;
    const why = lead?.evidence
      ? `<span class="attrib-reason" title="${escapeAttr(lead.evidence)}">“${escapeHtml(lead.evidence)}”</span>`
      : info.reasons_missing
        ? '<span class="sub">no reason saved — re-run the director</span>'
        : "";
    const bits = [];
    if (info.applied) {
      bits.push(
        `<span class="ok">applied: ${escapeHtml((info.applied.fields || []).join(", "))}</span> <button type="button" class="link-btn" data-act="undo">undo</button>`
      );
    } else if (info.dismissed) {
      bits.push('<span class="sub">you kept yours</span>');
    } else if (!Object.keys(openDiffs(r)).length) {
      bits.push('<span class="ok">agrees</span>');
    }
    return `${bits.join(" ")}${why ? `<div>${why}</div>` : ""}`;
  }

  function attribRowHtml(r) {
    const b = r.beat;
    const d = openDiffs(r);
    const prop = r.info?.proposal || {};
    const lead = (r.info?.spans || []).find((s) => s.proposed)?.proposed || null;
    const cur = b.speaker?.entity_key || b.speaker_label || "";
    const sugg = (field, label) =>
      `<button type="button" class="sugg" data-take="${field}" title="Use the director's ${field}">→ ${escapeHtml(label)}</button>`;
    const spkSugg = d.speaker ? sugg("speaker", `${d.speaker.director}${dirConf(lead?.confidence)}`) : "";
    const moodSugg = d.mood ? sugg("mood", prop.tenor_mood_tone || "neutral") : "";
    const delSugg = d.delivery ? sugg("delivery", deliveryBrief(prop.delivery_notes)) : "";
    const text = (b.raw_text || b.tts_ready_text || "").replace(/\s+/g, " ").trim();
    const checked = state.attribSel.has(b.id) ? " checked" : "";
    return `<tr data-id="${escapeAttr(b.id)}" class="${r.reviewed ? "reviewed" : ""}${d.speaker ? " spk-diff" : ""}">
      <td><input type="checkbox" data-sel${checked} aria-label="Select line ${r.n}" /></td>
      <td class="attrib-line"><span class="sub">#${r.n}</span> <a href="#" data-open title="Open in Proof">${escapeHtml(
        text.length > 220 ? `${text.slice(0, 220)}…` : text
      )}</a></td>
      <td><select data-f="speaker">${castOptions(cur)}</select>${spkSugg}</td>
      <td><input type="text" data-f="mood" value="${escapeAttr(b.tenor_mood_tone || "")}" placeholder="neutral" />${moodSugg}</td>
      <td><span class="sub">${escapeHtml(deliveryBrief(b.delivery_notes || {}))}</span>${delSugg}</td>
      <td class="attrib-dir">${attribDirectorCell(r)}</td>
      <td><button type="button" data-act="review" class="${r.reviewed ? "" : "primary"}">${
        r.reviewed ? "Unmark" : "✓ Reviewed"
      }</button></td>
    </tr>`;
  }

  function renderAttrib() {
    if (state.tab !== "attrib") return;
    const a = state.dirAudit || {};
    const entries = attribEntries();
    const shown = attribVisible(entries);
    const open = entries.filter((r) => Object.keys(openDiffs(r)).length).length;
    const spk = entries.filter((r) => "speaker" in openDiffs(r)).length;
    const reviewed = entries.filter((r) => r.reviewed).length;
    const ran = entries.filter((r) => r.info).length;
    $("attribSummary").textContent = entries.length
      ? `${reviewed} / ${entries.length} dialogue lines reviewed · director run on ${ran} · ${open} open disagreement${
          open === 1 ? "" : "s"
        }${spk ? ` (${spk} on speaker)` : ""}${a.applied ? ` · ${a.applied} changed by the director` : ""}`
      : "No dialogue beats in this project yet.";
    const live = new Set(shown.map((r) => r.beat.id));
    for (const id of [...state.attribSel]) if (!live.has(id)) state.attribSel.delete(id);
    $("attribRows").innerHTML = shown.length
      ? shown.map(attribRowHtml).join("")
      : `<tr><td colspan="7" class="hint">Nothing here for this filter.</td></tr>`;
    $("attribSelAll").checked = shown.length > 0 && shown.every((r) => state.attribSel.has(r.beat.id));
    const n = state.attribSel.size;
    $("attribSelCount").textContent = n ? `${n} selected` : "";
    $("btnAttribApplySel").disabled = !n;
    $("btnAttribReviewSel").disabled = !n;
    $("btnAttribKeepSel").disabled = !n;
    $("btnAttribApplyAll").disabled = !open;
  }

  function setAttribStatus(msg) {
    $("attribStatus").textContent = msg || "";
  }

  function applyFieldsChosen() {
    return [...document.querySelectorAll("input[data-apply-field]")].filter((el) => el.checked).map((el) => el.dataset.applyField);
  }

  async function attribApply(beatIds, fields) {
    if (!fields.length) throw new Error("Tick at least one of speaker, mood or delivery to apply.");
    const res = await api("/api/director-audit/apply", {
      method: "POST",
      body: JSON.stringify({ beat_ids: beatIds, fields }),
    });
    state.dirAudit = res;
    await refreshBeats();
    const skipped = (res.skipped || []).length;
    setAttribStatus(
      `Applied the director's ${fields.join(", ")} to ${res.applied_now} line${res.applied_now === 1 ? "" : "s"}${
        skipped ? ` · ${skipped} skipped (${res.skipped[0].reason})` : ""
      }. Use “undo” on any line to restore your value.`
    );
  }

  async function refreshBeats() {
    const data = await api("/api/job");
    state.beats = data.beats || state.beats;
    render();
  }

  async function attribPatch(beatId, patch) {
    const data = await api(`/api/beats/${beatId}/patch`, { method: "POST", body: JSON.stringify(patch) });
    replaceBeat(data.beat);
    await loadDirectorAudit();
    render();
    setAttribStatus("Saved.");
  }

  async function attribReview(beatIds, reviewed) {
    state.dirAudit = await api("/api/director-audit/review", {
      method: "POST",
      body: JSON.stringify({ beat_ids: beatIds, reviewed }),
    });
    render();
  }

  function render() {
    updateProgress();
    renderAttrib();
    renderCast();
    renderList();
    fillInspector(currentBeat());
    if (state.tab === "finishing") updateFinishingPanel();
  }

  function clearJobState() {
    stopDryRun();
    player.removeAttribute("src");
    state.job = null;
    state.beats = [];
    state.cast = [];
    state.dirAudit = null;
    state.dirResult = null;
    state.index = 0;
    state.scriptText = "";
    $("scriptPreview").textContent = "Generate a script to preview it here.";
    $("buildAudioStatus").textContent = "";
    $("buildBookStatus").textContent = "";
    $("linkAudiobook").hidden = true;
    $("titleInput").value = "";
    setFinishStatus("");
  }

  async function loadDirectorAudit() {
    if (!state.activeJob) {
      state.dirAudit = null;
      return;
    }
    try {
      state.dirAudit = await api("/api/director-audit");
    } catch {
      state.dirAudit = null;
    }
  }

  async function loadJob() {
    if (!state.activeJob) {
      clearJobState();
      render();
      setStatus("No project selected — use the project menu or Pipeline → New project.");
      return;
    }
    setStatus("Loading…");
    await api("/api/ready", { method: "POST", body: "{}" });
    const [data, voices, audit] = await Promise.all([
      api("/api/job"),
      api("/api/voices"),
      api("/api/director-audit").catch(() => null),
    ]);
    state.job = data;
    state.beats = data.beats || [];
    state.cast = data.cast || voices.cast || [];
    state.dirAudit = audit;
    state.voices = {
      profiles: voices.profiles || [],
      references: voices.references || [],
      mood_buckets: voices.mood_buckets || DEFAULT_MOOD_BUCKETS,
      banks: voices.banks || {},
      engines: voices.engines || null,
    };
    $("titleInput").value = data.title || "";
    document.title = `${data.title || "Proof"} · SmartNarrator`;
    state.index = 0;
    const first = state.beats.findIndex((b) => !b.empty && !b.proof_ok);
    if (first >= 0) {
      state.index = visibleBeats().findIndex((b) => b.id === state.beats[first].id);
      if (state.index < 0) state.index = 0;
    }
    render();
    setStatus(
      state.beats.length
        ? ""
        : "No beats yet — run “Resume analysis” on the Pipeline tab to analyze this manuscript."
    );
  }

  // ---------------------------------------------------------------- projects

  function projectProgress(p) {
    const parts = [p.status];
    if (p.chapter_count) parts.push(`${p.chapter_count} ch`);
    if (p.beat_count) {
      parts.push(`${p.beats_proof_ok}/${p.beat_count} beats OK`);
      parts.push(`${p.beats_synthesized}/${p.beat_count} audio`);
    } else if (p.chunk_count) {
      parts.push(`${p.chunks_analyzed}/${p.chunk_count} chunks analyzed`);
    }
    return parts.join(" · ");
  }

  function renderProjects() {
    const sel = $("projectSelect");
    sel.innerHTML = "";
    if (!state.projects.length) {
      const opt = document.createElement("option");
      opt.textContent = "(no projects yet)";
      opt.value = "";
      sel.appendChild(opt);
      sel.disabled = true;
    } else {
      sel.disabled = false;
      for (const p of state.projects.filter((x) => !x.archived || x.job_id === state.activeJob)) {
        const opt = document.createElement("option");
        opt.value = p.job_id;
        opt.textContent = `${p.title || "Untitled"} — ${projectProgress(p)} — ${p.job_id}`;
        opt.title = p.job_id;
        sel.appendChild(opt);
      }
      sel.value = state.activeJob || "";
    }
    renderProjectsTable();
    const active = state.projects.find((p) => p.job_id === state.activeJob);
    $("pipelineProjectLabel").textContent = active
      ? `${active.title || "Untitled"} · ${projectProgress(active)}`
      : "No project selected";
  }

  async function loadProjects() {
    const data = await api("/api/projects");
    state.projects = data.projects || [];
    state.activeJob = data.active || null;
    state.workDir = data.work_dir || "";
    renderProjects();
    return data;
  }

  async function switchProject(jobId) {
    if (!jobId || jobId === state.activeJob) return;
    const data = await api("/api/projects/select", {
      method: "POST",
      body: JSON.stringify({ job_id: jobId }),
    });
    state.projects = data.projects || state.projects;
    state.activeJob = data.active;
    renderProjects();
    clearJobState();
    await loadJob();
    pollTasks();
    loadRuns().catch(() => {});
  }

  // ---------------------------------------------------------------- projects home

  function parseTime(v) {
    if (v === null || v === undefined || v === "") return null;
    const d = typeof v === "number" ? new Date(v * 1000) : new Date(v);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  function relTime(v) {
    const d = parseTime(v);
    if (!d || d.getTime() <= 0) return "never";
    const sec = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (sec < 60) return "just now";
    if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} h ago`;
    if (sec < 86400 * 30) return `${Math.floor(sec / 86400)} d ago`;
    return d.toLocaleDateString();
  }

  function fmtWhen(v) {
    const d = parseTime(v);
    return d ? d.toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "—";
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined) return "";
    const s = Math.round(sec);
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }

  function miniBar(label, done, total) {
    const pct = total ? Math.min(100, (100 * done) / total) : 0;
    return `<div class="mini-bar"><span>${label}</span><span class="track"><span class="${
      total && done >= total ? "done" : ""
    }" style="width:${pct}%"></span></span><span>${done}/${total}</span></div>`;
  }

  function runChip(status) {
    return `<span class="run-chip ${escapeAttr(status)}">${escapeHtml(status)}</span>`;
  }

  function renderProjectsTable() {
    $("workDirLabel").textContent = state.workDir || "work/";
    const archivedCount = state.projects.filter((p) => p.archived).length;
    const shown = state.projects.filter((p) => state.showArchived || !p.archived);
    $("emptyState").hidden = state.projects.length > 0;
    $("projectsCard").hidden = state.projects.length === 0;
    $("archivedToggle").hidden = archivedCount === 0;
    $("archivedLabel").textContent = `Show archived (${archivedCount})`;
    $("showArchived").checked = state.showArchived;
    const attention = state.projects.filter((p) => p.needs_attention);
    $("projectsDot").hidden = attention.length === 0;
    $("projectsDot").title = attention.length
      ? `${attention.length} project(s) need attention`
      : "";
    const head = `<div class="project-row head"><span>Project</span><span>Stage</span><span>Progress</span><span>Last activity</span><span>Last run</span><span></span></div>`;
    const rows = shown.map((p) => {
      const bars = [];
      if (p.chunk_count) bars.push(miniBar("analyzed", p.chunks_analyzed, p.chunk_count));
      if (p.beat_count) {
        bars.push(miniBar("proofed", p.beats_proof_ok, p.beat_count));
        bars.push(miniBar("audio", p.beats_synthesized, p.beat_count));
      }
      const run = p.last_run;
      const runCell = run
        ? `${runChip(run.status)} <span class="project-when">${escapeHtml(run.action)} · ${escapeHtml(
            relTime(run.ended_at || run.started_at)
          )}</span>${run.error ? `<p class="run-error">${escapeHtml(run.error)}</p>` : ""}`
        : `<span class="project-when">—</span>`;
      const failedNote = p.chunks_failed
        ? `<small>${p.chunks_failed} failed chunk(s) — rerun Resume analysis</small>`
        : "";
      const id = escapeAttr(p.job_id);
      const cls = `${p.job_id === state.activeJob ? " active" : ""}${p.archived ? " archived" : ""}`;
      return `<div class="project-row${cls}" data-job="${id}">
        <div><div class="project-title">${escapeHtml(p.title || "Untitled")}${
          p.archived ? '<span class="archived-tag">archived</span>' : ""
        }</div>
          <div class="project-id">${escapeHtml(p.job_id)} · ${p.chapter_count} ch</div></div>
        <div class="project-stage">${escapeHtml(p.stage || p.status)}${failedNote}
          <small>job: ${escapeHtml(p.status)}</small></div>
        <div class="mini-bars">${bars.join("") || '<span class="project-when">—</span>'}</div>
        <div class="project-when">${escapeHtml(relTime(p.last_activity))}</div>
        <div>${runCell}</div>
        <div class="project-actions">
          <button type="button" class="primary" data-open="proof" data-job="${id}">Open</button>
          <button type="button" data-open="pipeline" data-job="${id}">Pipeline</button>
          <details class="row-menu">
            <summary aria-label="More actions" title="More actions">&#x22EF;</summary>
            <div class="row-menu-items">
              <button type="button" data-act="rename" data-job="${id}">Rename…</button>
              <button type="button" data-act="${p.archived ? "unarchive" : "archive"}" data-job="${id}">${
                p.archived ? "Unarchive" : "Archive"
              }</button>
              <button type="button" class="danger" data-act="delete" data-job="${id}">Delete…</button>
            </div>
          </details>
        </div>
      </div>`;
    });
    $("projectsTable").innerHTML = rows.length
      ? head + rows.join("")
      : '<p class="hint">All projects are archived. Tick “Show archived” to see them.</p>';
  }

  // ---------------------------------------------------------------- dialog

  function askDialog({ title, html = "", input = null, okLabel = "OK", danger = false }) {
    return new Promise((resolve) => {
      const box = $("dialog");
      const ok = $("dialogOk");
      const field = $("dialogInput");
      $("dialogTitle").textContent = title;
      $("dialogBody").innerHTML = html;
      $("dialogInputWrap").hidden = !input;
      $("dialogInputLabel").textContent = input?.label || "";
      field.value = input?.value || "";
      field.placeholder = input?.placeholder || "";
      ok.textContent = okLabel;
      ok.classList.toggle("danger", danger);
      const valid = () => {
        if (!input) return true;
        const v = field.value.trim();
        return input.mustEqual !== undefined ? v === input.mustEqual : v.length > 0;
      };
      const sync = () => {
        ok.disabled = !valid();
      };
      const finish = (value) => {
        box.hidden = true;
        field.oninput = null;
        field.onkeydown = null;
        $("dialogForm").onsubmit = null;
        $("dialogCancel").onclick = null;
        box.onclick = null;
        state.dialogClose = null;
        resolve(value);
      };
      field.oninput = sync;
      $("dialogForm").onsubmit = (ev) => {
        ev.preventDefault();
        if (valid()) finish(input ? field.value.trim() : true);
      };
      field.onkeydown = (ev) => {
        if (ev.key === "Enter") $("dialogForm").requestSubmit();
      };
      $("dialogCancel").onclick = () => finish(null);
      box.onclick = (ev) => {
        if (ev.target === box) finish(null);
      };
      state.dialogClose = () => finish(null);
      sync();
      box.hidden = false;
      (input ? field : ok).focus();
      if (input) field.select();
    });
  }

  function fmtBytes(n) {
    if (!n) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / 1024 ** i).toFixed(i ? 1 : 0)} ${units[i]}`;
  }

  // ---------------------------------------------------------------- lifecycle

  async function applyProjectsPayload(data) {
    const previous = state.activeJob;
    state.projects = data.projects || [];
    state.activeJob = data.active || null;
    state.workDir = data.work_dir || state.workDir;
    renderProjects();
    loadRecentRuns().catch(() => {});
    if (state.activeJob !== previous) {
      clearJobState();
      await loadJob();
      loadRuns().catch(() => {});
    }
  }

  function projectById(jobId) {
    return state.projects.find((p) => p.job_id === jobId) || null;
  }

  async function renameProject(jobId) {
    const p = projectById(jobId);
    if (!p) return;
    const title = await askDialog({
      title: "Rename project",
      html: `<p>Project <code>${escapeHtml(jobId)}</code></p>`,
      input: { label: "Title", value: p.title || "" },
      okLabel: "Rename",
    });
    if (!title || title === p.title) return;
    const data = await api("/api/projects/rename", {
      method: "POST",
      body: JSON.stringify({ job_id: jobId, title }),
    });
    await applyProjectsPayload(data);
    if (jobId === state.activeJob) {
      $("titleInput").value = title;
      if (state.job) state.job.title = title;
      document.title = `${title} · SmartNarrator`;
    }
    setPipelineStatus(`Renamed to “${title}”.`);
  }

  async function archiveProject(jobId, archived) {
    const p = projectById(jobId);
    const data = await api("/api/projects/archive", {
      method: "POST",
      body: JSON.stringify({ job_id: jobId, archived }),
    });
    await applyProjectsPayload(data);
    const name = p?.title || jobId;
    setPipelineStatus(
      archived
        ? `Archived “${name}”. It is hidden from the list; tick “Show archived” to find it.`
        : `Restored “${name}”.`
    );
  }

  async function deleteProject(jobId) {
    const p = projectById(jobId);
    if (!p) return;
    const info = await api(`/api/projects/info?job_id=${encodeURIComponent(jobId)}`);
    const phrase = (p.title || "").trim() || jobId;
    const ok = await askDialog({
      title: "Delete project permanently?",
      html: `<p>This deletes <strong>${escapeHtml(p.title || "Untitled")}</strong> and everything in
        <code>${escapeHtml(info.path)}</code> — ${info.files} files, ${escapeHtml(fmtBytes(info.bytes))}:
        the pipeline database, beats, cast, rendered audio and masters.</p>
        <p class="warn">This cannot be undone. Archive instead if you only want it out of the way.</p>
        <p>Shared voices under <code>voices/</code> and the run logs in <code>work/_ui_logs</code> are kept.</p>`,
      input: { label: `Type “${phrase}” to confirm`, value: "", placeholder: phrase, mustEqual: phrase },
      okLabel: "Delete project",
      danger: true,
    });
    if (!ok) return;
    const data = await api("/api/projects/delete", {
      method: "POST",
      body: JSON.stringify({ job_id: jobId, confirm: jobId }),
    });
    await applyProjectsPayload(data);
    loadRecentRuns().catch(() => {});
    setPipelineStatus(`Deleted “${p.title || jobId}” (${fmtBytes(data.result?.bytes || 0)} freed).`);
  }

  async function openProject(jobId, tab) {
    if (jobId !== state.activeJob) {
      await withBusy(() => switchProject(jobId), {
        title: "Opening project…",
        detail: "Loading beats, cast, and voices for the selected project.",
      });
    }
    setTab(tab);
  }

  // ---------------------------------------------------------------- run history

  function renderRunList(el, runs, { showProject = false } = {}) {
    for (const r of runs) state.runIndex[r.id] = r;
    if (!runs.length) {
      el.innerHTML = '<p class="hint">No runs yet.</p>';
      return;
    }
    el.innerHTML = runs
      .map((r) => {
        const proj = showProject
          ? state.projects.find((p) => p.job_id === r.job_id)?.title ||
            (r.job_id ? `${r.job_id} (deleted project)` : "(no project)")
          : "";
        const dur = fmtDuration(r.duration_s);
        const code =
          r.returncode === null || r.returncode === undefined || r.status === "succeeded"
            ? ""
            : ` · exit ${r.returncode}`;
        return `<button type="button" class="run-item" data-run="${escapeAttr(r.id)}">
          <span>${escapeHtml(fmtWhen(r.ended_at || r.started_at))}</span>
          <span>${escapeHtml(r.action)}</span>
          <span>${runChip(r.status)}</span>
          <span class="run-what">${proj ? `<strong>${escapeHtml(proj)}</strong>` : ""}
            ${r.error ? `<span class="run-error">${escapeHtml(r.error)}</span>` : ""}
            <small>${escapeHtml(r.command || "")}${dur ? ` · ${dur}` : ""}${code}</small></span>
        </button>`;
      })
      .join("");
  }

  async function loadRuns() {
    const job = state.activeJob;
    if (!job) {
      renderRunList($("runHistory"), []);
      return;
    }
    const data = await api(`/api/runs?job_id=${encodeURIComponent(job)}&limit=30`);
    if (job === state.activeJob) renderRunList($("runHistory"), data.runs || []);
  }

  async function loadRecentRuns() {
    const data = await api("/api/runs?limit=12");
    renderRunList($("recentRuns"), data.runs || [], { showProject: true });
  }

  async function openRun(runId) {
    const r = state.runIndex[runId];
    if (!r) return;
    $("runViewerTitle").textContent = `${r.action}: ${r.status}`;
    const dur = fmtDuration(r.duration_s);
    $("runViewerMeta").textContent =
      `smartnarrator ${r.command || ""} · ${fmtWhen(r.started_at)}${dur ? ` · ${dur}` : ""}` +
      (r.returncode === null || r.returncode === undefined ? "" : ` · exit ${r.returncode}`) +
      (r.error ? ` · ${r.error}` : "");
    const log = $("runViewerLog");
    log.textContent = "Loading…";
    $("runViewer").hidden = false;
    try {
      const data = await api(`/api/runs/log?name=${encodeURIComponent(r.log_name || "")}&tail=3000`);
      log.textContent =
        (data.truncated ? `… (showing last 3000 of ${data.line_count} lines)\n` : "") +
          data.lines.join("\n") || "(empty log)";
    } catch (err) {
      log.textContent = String(err.message || err);
    }
    log.scrollTop = log.scrollHeight;
  }

  // ---------------------------------------------------------------- CLI tasks

  function setVoicesStatus(msg) {
    $("voicesStatus").textContent = msg || "";
    setStatus(msg);
  }

  function setPipelineStatus(msg) {
    $("pipelineStatus").textContent = msg || "";
    $("voicesStatus").textContent = msg || "";
    $("projectsStatus").textContent = msg || "";
  }

  function formatTaskProgress(t, running) {
    const p = t?.progress || {};
    const hasTotal = p.total !== null && p.total !== undefined && p.total > 0;
    const step = hasTotal
      ? `${p.done ?? 0} / ${p.total} ${p.unit || "steps"}${
          p.pct !== null && p.pct !== undefined ? ` (${p.pct}%)` : ""
        }`
      : running
        ? "working…"
        : t?.status || "";
    const metaParts = [];
    if (p.elapsed_s !== null && p.elapsed_s !== undefined && p.elapsed_s >= 1) {
      metaParts.push(`${formatDurationShort(p.elapsed_s)} elapsed`);
    }
    if (running && p.eta_s) {
      metaParts.push(formatEta(p.eta_s));
    }
    return {
      hasTotal,
      pct: hasTotal ? Math.min(100, Math.max(0, Number(p.pct || 0))) : null,
      step,
      meta: metaParts.join(" · "),
      detail: p.detail || (t?.error ? t.error : ""),
    };
  }

  function renderTask(data) {
    const t = data.current;
    const running = Boolean(data.running);
    $("taskDot").hidden = !running;
    $("btnTaskCancel").disabled = !running;
    for (const id of [
      "btnTaskResume",
      "btnTaskAudit",
      "btnTaskActing",
      "btnTaskCast",
      "btnTaskSynth",
      "btnTaskResynthAll",
      "btnTaskMaster",
    ]) {
      if ($(id)) $(id).disabled = running || !state.activeJob;
    }
    if ($("btnDirAuditStory")) $("btnDirAuditStory").disabled = running || !state.activeJob;
    if ($("btnAttribRun")) $("btnAttribRun").disabled = running || !state.activeJob;
    $("btnIngest").disabled = running;

    const banner = $("taskBanner");
    const progWrap = $("taskProgressWrap");
    if (!t || (!running && state.bannerDismissedId === t.id)) {
      if (banner) banner.hidden = true;
    } else if (banner) {
      const info = formatTaskProgress(t, running);
      banner.hidden = false;
      banner.classList.toggle("is-failed", t.status === "failed" || t.status === "cancelled");
      banner.classList.toggle("is-done", t.status === "succeeded");
      $("taskBannerTitle").textContent = running
        ? `${t.action} · ${info.step}`
        : `${t.action}: ${t.status}${info.hasTotal ? ` · ${info.step}` : ""}`;
      $("taskBannerMeta").textContent = info.meta;
      $("taskBannerDetail").textContent = info.detail;
      $("btnBannerCancel").hidden = !running;
      $("btnBannerDismiss").hidden = running;
      const fill = $("taskBannerFill");
      if (running && info.pct === null) {
        fill.classList.add("indeterminate");
        fill.style.width = "28%";
      } else {
        fill.classList.remove("indeterminate");
        fill.style.width = `${info.pct !== null ? info.pct : t.status === "succeeded" ? 100 : 0}%`;
      }
    }

    const label = $("taskLabel");
    label.classList.remove("task-failed", "task-ok");
    if (!t) {
      label.textContent = "Idle";
      $("taskCommand").textContent = "";
      if (progWrap) progWrap.hidden = true;
    } else {
      const info = formatTaskProgress(t, running);
      const when = t.ended_at ? ` · ended ${t.ended_at}` : ` · started ${t.started_at}`;
      const code = t.returncode === null || t.returncode === undefined ? "" : ` (exit ${t.returncode})`;
      label.textContent = `${t.action}: ${t.status}${code}${when}`;
      if (t.status === "failed" || t.status === "cancelled") label.classList.add("task-failed");
      if (t.status === "succeeded") label.classList.add("task-ok");
      if (progWrap) {
        progWrap.hidden = false;
        $("taskProgressStep").textContent = info.step;
        $("taskProgressEta").textContent = info.meta;
        const pBar = $("taskProgressBar");
        if (running && info.pct === null) {
          pBar.classList.add("indeterminate");
          pBar.style.width = "28%";
        } else {
          pBar.classList.remove("indeterminate");
          pBar.style.width = `${info.pct !== null ? info.pct : t.status === "succeeded" ? 100 : 0}%`;
        }
      }
      $("taskCommand").textContent = `smartnarrator ${t.command}  ·  log: ${t.log_path}`;
      const log = $("taskLog");
      const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
      log.textContent = (t.tail || []).join("\n") || "(no output yet)";
      if (nearBottom) log.scrollTop = log.scrollHeight;
    }
    $("eventsLog").textContent = (data.events || [])
      .map((line) => {
        try {
          const ev = JSON.parse(line);
          const d = ev.detail || {};
          const extra = d.event ? ` ${d.event}` : "";
          const why = d.reason ? ` (${d.reason})` : "";
          return `${ev.ts}  ${ev.entity_type}:${String(ev.entity_id).slice(-6)}  ${
            ev.from_status || ""
          }→${ev.to_status}${extra}${why}`;
        } catch {
          return line;
        }
      })
      .join("\n") || "—";
  }

  async function onTaskFinished(t) {
    await loadProjects();
    loadRuns().catch(() => {});
    loadRecentRuns().catch(() => {});
    if (t.action === "ingest") {
      if (t.status === "succeeded" && t.result_job_id) {
        setPipelineStatus(`Ingested project ${t.result_job_id}. Next: Resume analysis.`);
        clearJobState();
        await loadJob();
      } else {
        setPipelineStatus(`Ingest ${t.status}${t.error ? `: ${t.error}` : ""} (open it under Recent runs).`);
      }
      return;
    }
    if (t.job_id && t.job_id === state.activeJob && !state.busy) {
      if (t.action === "director-audit") {
        await loadDirectorAudit();
        render();
      } else {
        await loadJob();
      }
    }
    setPipelineStatus(
      t.status === "succeeded"
        ? `${t.action} finished.`
        : `${t.action} ${t.status}${t.error ? `: ${t.error}` : ""}`
    );
  }

  async function pollTasks() {
    if (state.taskTimer) {
      clearTimeout(state.taskTimer);
      state.taskTimer = null;
    }
    let data;
    try {
      data = await api("/api/tasks/current?tail=200&events=30");
    } catch (err) {
      setPipelineStatus(String(err.message || err));
      state.taskTimer = setTimeout(pollTasks, 4000);
      return;
    }
    renderTask(data);
    const t = data.current;
    if (t) {
      const changed = t.id !== state.taskSeenId || t.status !== state.taskSeenStatus;
      const wasRunning = state.taskSeenId === t.id && state.taskSeenStatus === "running";
      state.taskSeenId = t.id;
      state.taskSeenStatus = t.status;
      if (changed && wasRunning && t.status !== "running") {
        await onTaskFinished(t).catch((err) => setPipelineStatus(String(err.message || err)));
      } else if (
        data.running &&
        t.action === "director-audit" &&
        t.job_id === state.activeJob &&
        !state.busy
      ) {
        state.auditPollTick = (state.auditPollTick + 1) % 5;
        if (state.auditPollTick === 0) {
          await loadDirectorAudit();
          renderList();
          renderAttrib();
        }
      }
    }
    if (data.running) state.taskTimer = setTimeout(pollTasks, 1500);
  }

  async function startTask(action, options = {}) {
    const data = await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ action, options }),
    });
    state.bannerDismissedId = null;
    state.taskSeenId = data.task.id;
    state.taskSeenStatus = "running";
    setPipelineStatus(`Started: smartnarrator ${data.task.command}`);
    await pollTasks();
  }

  async function ingestManuscript() {
    const file = $("fileManuscript").files?.[0];
    if (!file) {
      setPipelineStatus("Choose a .txt, .md or .epub manuscript first.");
      return;
    }
    const res = await fetch("/api/projects/ingest", {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Filename": encodeURIComponent(file.name),
        "X-Title": encodeURIComponent(($("ingestTitle").value || "").trim()),
      },
      body: file,
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || res.statusText);
    state.taskSeenId = data.task.id;
    state.taskSeenStatus = "running";
    setPipelineStatus(`Ingesting ${file.name}…`);
    $("fileManuscript").value = "";
    await pollTasks();
  }

  async function saveTitle() {
    const title = ($("titleInput").value || "").trim();
    if (!title) {
      $("titleInput").value = state.job?.title || "";
      return;
    }
    if (state.job && title === state.job.title) return;
    const data = await api("/api/job", {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
    if (state.job) state.job.title = data.title;
    document.title = `${data.title} · SmartNarrator`;
    $("finishStatus").textContent = "Project title saved.";
    loadProjects().catch(() => {});
  }

  async function uploadZip(path, file) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/zip" },
      body: file,
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || res.statusText);
    return data;
  }

  function downloadUrl(url, filename) {
    const a = document.createElement("a");
    a.href = url;
    if (filename) a.download = filename;
    a.click();
  }

  async function generateScript() {
    const data = await api("/api/script");
    state.scriptText = data.text || "";
    state.scriptFilename = data.filename || "script.txt";
    $("scriptPreview").textContent = state.scriptText || "(empty)";
    setFinishStatus(`Script · ${data.beat_count || 0} beats`);
    $("scriptCard")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function downloadScript() {
    if (!state.scriptText) {
      generateScript().then(() => {
        const blob = new Blob([state.scriptText], { type: "text/plain;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        downloadUrl(url, state.scriptFilename);
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      });
      return;
    }
    const blob = new Blob([state.scriptText], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    downloadUrl(url, state.scriptFilename);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  // Force re-synthesis of every beat as a background task; the page stays usable and
  // the Pipeline tab shows progress (Cancel works there too).
  async function resynthEverything(what) {
    const n = speakableBeats().length;
    const ok = await askDialog({
      title: "Re-synthesize every beat?",
      html: `<p>This regenerates audio for all <strong>${n}</strong> beats with the current voices, moods and text. It runs in the background and can take a while; you can keep working and watch progress on the Pipeline tab.</p>`,
      okLabel: "Re-synth everything",
    });
    if (!ok) return;
    if (!(await confirmDirectorReviewed(what))) return;
    await startTask("synth", { force: true });
    setTab("pipeline");
  }

  async function buildAudiobook() {
    const keepWavs = Boolean($("keepChapterWavs")?.checked);
    const data = await api("/api/build-audiobook", {
      method: "POST",
      body: JSON.stringify({ keep_chapter_wavs: keepWavs }),
    });
    const wavNote = data.keep_chapter_wavs ? " (chapter WAVs kept)" : "";
    $("buildBookStatus").textContent = data.mp3_path
      ? `MP3 ready: ${data.mp3_path}${wavNote}`
      : "Build finished.";
    $("linkAudiobook").hidden = !data.mp3_path;
    await loadJob();
  }

  function stopDryRun({ keepIndex = false } = {}) {
    state.dryPlaying = false;
    state.dryPaused = false;
    dryPlayer.pause();
    dryPlayer.removeAttribute("src");
    dryPlayer.load();
    if (!keepIndex) state.dryIndex = 0;
    paintDryNow();
  }

  function playDryAt(index) {
    const dry = dryRunBeats();
    if (!dry.length) {
      $("dryNowMeta").textContent = "";
      $("dryNowPlaying").textContent = "No beat audio yet — Build Audio first.";
      return;
    }
    state.dryIndex = Math.max(0, Math.min(index, dry.length - 1));
    const beat = dry[state.dryIndex];
    paintDryNow();
    const bust = beat.content_hash || Date.now();
    dryPlayer.src = `/api/beats/${beat.id}/audio?h=${encodeURIComponent(bust)}`;
    state.dryPlaying = true;
    state.dryPaused = false;
    dryPlayer.play().catch(() => {});
  }

  function resumeDryRun() {
    if (state.dryPaused && dryPlayer.src) {
      state.dryPlaying = true;
      state.dryPaused = false;
      dryPlayer.play().catch(() => {});
      return;
    }
    playDryAt(state.dryIndex);
  }

  function pauseDryRun() {
    if (!state.dryPlaying) return;
    dryPlayer.pause();
    state.dryPaused = true;
    state.dryPlaying = false;
  }

  function stepDry(delta) {
    const dry = dryRunBeats();
    if (!dry.length) {
      paintDryNow();
      return;
    }
    const next = Math.max(0, Math.min(dry.length - 1, state.dryIndex + delta));
    if (next === state.dryIndex) {
      paintDryNow();
      return;
    }
    const stayPaused = state.dryPaused && !state.dryPlaying;
    playDryAt(next);
    if (stayPaused) {
      dryPlayer.pause();
      state.dryPlaying = false;
      state.dryPaused = true;
    }
  }

  function openDryInProof() {
    const dry = dryRunBeats();
    const beat = dry[state.dryIndex];
    if (!beat) return;
    pauseDryRun();
    const vis = visibleBeats();
    let idx = vis.findIndex((b) => b.id === beat.id);
    if (idx < 0) {
      $("onlyUnproofed").checked = false;
      state.onlyUnproofed = false;
      idx = state.beats.findIndex((b) => b.id === beat.id);
      state.index = Math.max(0, idx);
    } else {
      state.index = idx;
    }
    setTab("proof");
    render();
  }

  dryPlayer.addEventListener("ended", () => {
    if (!state.dryPlaying && !state.dryPaused) return;
    const dry = dryRunBeats();
    const beat = dry[state.dryIndex];
    const gap = Math.max(0, Number(beat?.pause_after_ms || 0));
    const next = state.dryIndex + 1;
    if (next >= dry.length) {
      stopDryRun();
      $("dryNowMeta").textContent = "";
      $("dryNowPlaying").textContent = "Dry run complete.";
      return;
    }
    window.setTimeout(() => {
      if (state.dryPaused) return;
      playDryAt(next);
    }, Math.min(gap, 5000) + 200);
  });

  function readVoiceForm(card) {
    const ref = card.querySelector("[data-ref]").value;
    const pinEmo = Boolean(card.querySelector("[data-pin-emo]")?.checked);
    const emo = Array.from({ length: EMO_LABELS.length }, () => 0);
    card.querySelectorAll("[data-emo]").forEach((el) => {
      emo[Number(el.dataset.emo)] = Number(el.value || 0);
    });
    const referenceBank = {};
    card.querySelectorAll("[data-mood-ref]").forEach((sel) => {
      const mood = sel.dataset.moodRef;
      if (mood) referenceBank[mood] = sel.value || "";
    });
    const duration = Number(card.querySelector("[data-duration]").value);
    const speedField = Number(card.querySelector("[data-speed]").value);
    // Duration factor is what IndexTTS uses; keep speed as the inverse for storage.
    const durationFactor =
      Number.isFinite(duration) && duration > 0
        ? duration
        : Number.isFinite(speedField) && speedField > 0
          ? 1 / speedField
          : 1.08;
    const speed =
      Number.isFinite(speedField) && speedField > 0 ? speedField : 1 / durationFactor;
    return {
      reference_audio_path: ref || undefined,
      reference_bank: referenceBank,
      is_narrator: card.dataset.narrator === "1",
      profile_name: card.querySelector("[data-name]").value.trim() || undefined,
      speed,
      pitch: 0,
      emotion_baseline: card.querySelector("[data-baseline]").value.trim() || "calm",
      engine_params: {
        emo_alpha: pinEmo ? Number(card.querySelector("[data-emo-alpha]").value) : null,
        duration_factor: durationFactor,
        lang: (card.querySelector("[data-lang]").value || "EN").toUpperCase(),
        emo_vector: pinEmo ? emo : null,
      },
    };
  }

  async function auditionRawClip(pathStr, label) {
    if (!pathStr) {
      setStatus("No reference WAV selected for that slot.");
      return;
    }
    const preview = $("voicePreview");
    const appliedEl = $("previewApplied");
    if (preview._blobUrl) {
      URL.revokeObjectURL(preview._blobUrl);
      preview._blobUrl = null;
    }
    preview.src = `/api/voices/ref?path=${encodeURIComponent(pathStr)}`;
    appliedEl.textContent = `raw reference clip (${label}):\n${pathStr}`;
    await preview.play().catch(() => {});
    setStatus(`Playing raw reference clip (${label})`);
  }

  async function saveCharacterVoice(card) {
    const entity = card.dataset.entity;
    const body = readVoiceForm(card);
    delete body.is_narrator;
    if (!body.reference_audio_path) {
      // Keep current reference — still save params / mood bank.
      delete body.reference_audio_path;
    }
    setStatus(`Saving voice for ${entity}…`);
    const data = await api(`/api/cast/${encodeURIComponent(entity)}/voice`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    state.cast = data.cast || state.cast;
    const voices = await api("/api/voices");
    state.voices = {
      profiles: voices.profiles || [],
      references: voices.references || [],
      mood_buckets: voices.mood_buckets || DEFAULT_MOOD_BUCKETS,
      banks: voices.banks || {},
      engines: voices.engines || null,
    };
    render();
    setStatus(`Saved ${entity} voice — Re-synth character to hear changes`);
  }

  async function previewCharacterVoice(card) {
    const body = readVoiceForm(card);
    const castEntry = state.cast.find((c) => c.entity_key === card.dataset.entity);
    const mergedBank = { ...(castEntry?.discovered_reference_bank || {}) };
    for (const [mood, val] of Object.entries(body.reference_bank || {})) {
      if (val) mergedBank[mood] = val;
    }
    const fallbackRef = body.reference_audio_path || castEntry?.reference_audio_path || "";
    if (!fallbackRef && !Object.keys(mergedBank).length) {
      throw new Error("Choose a primary or mood reference clip first");
    }
    const defaultMood = body.is_narrator ? "calm" : "neutral";
    const previewMood =
      card.querySelector("[data-preview-mood]")?.value || defaultMood;
    const pinChecked = Boolean(card.querySelector("[data-pin-emo]")?.checked);
    // Let the Preview mood selector actually preview that mood even if a static
    // vector was pinned under Advanced controls; warn so the user knows to unpin.
    const previewParams = { ...body.engine_params };
    if (previewMood !== defaultMood || !pinChecked) {
      delete previewParams.emo_vector;
      delete previewParams.emo_alpha;
    }
    const deliveryNotes =
      previewMood === "whisper"
        ? { whisper: true, intensity: "low", pace: "slow" }
        : previewMood === "angry" || previewMood === "urgent"
          ? {
              intensity: "high",
              pace: previewMood === "urgent" ? "fast" : "moderate",
              shout: previewMood === "angry",
            }
          : previewMood === "sad"
            ? { intensity: "medium", pace: "slow" }
            : previewMood === "tense" || previewMood === "amused"
              ? { intensity: "medium" }
              : {};
    const line = (card.querySelector("[data-preview-text]")?.value || "").trim();
    const preview = $("voicePreview");
    const appliedEl = $("previewApplied");
    if (preview._blobUrl) {
      URL.revokeObjectURL(preview._blobUrl);
      preview._blobUrl = null;
    }
    const data = await api("/api/voices/preview", {
      method: "POST",
      body: JSON.stringify({
        reference_audio_path: fallbackRef || undefined,
        reference_bank: mergedBank,
        is_narrator: body.is_narrator,
        speed: body.speed,
        pitch: 0,
        emotion_baseline: body.emotion_baseline,
        engine_params: previewParams,
        tenor_mood_tone: previewMood,
        delivery_notes: deliveryNotes,
        text: line || undefined,
      }),
    });
    const bin = atob(data.wav_base64 || "");
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const blob = new Blob([bytes], { type: "audio/wav" });
    const url = URL.createObjectURL(blob);
    preview._blobUrl = url;
    preview.src = url;
    const noteLines = [...(data.notes || [])];
    if (pinChecked) {
      noteLines.push(
        "Note: 'Pin a static emotion vector' is checked in Advanced controls — uncheck it and Save voice so story beats modulate by mood too."
      );
    }
    const notes = noteLines.join("\n");
    appliedEl.textContent =
      `mood: ${data.mood_bucket || previewMood} (${data.ref_source || "primary"})\n` +
      `clip: ${data.reference_audio_path || ""}\n` +
      `text: ${data.text || ""}\n` +
      `applied → IndexTTS:\n${JSON.stringify(data.applied || {}, null, 2)}` +
      (notes ? `\n\n${notes}` : "");
    await preview.play().catch(() => {});
    setStatus(
      `Playing ${data.mood_bucket || previewMood} preview (${data.ref_source || "primary"})`
    );
  }

  async function resynthCharacterVoice(card) {
    const entity = card.dataset.entity;
    // Persist current form values before synth so params take effect.
    await saveCharacterVoice(card);
    setStatus(`Re-synthesizing ${entity}…`);
    await api(`/api/cast/${encodeURIComponent(entity)}/resynth`, {
      method: "POST",
      body: "{}",
    });
    await loadJob();
    setStatus(`Re-synth done for ${entity}`);
  }

  async function goVis(delta) {
    const vis = visibleBeats();
    if (!vis.length) return;
    await flushAutosave();
    state.index = Math.max(0, Math.min(vis.length - 1, state.index + delta));
    render();
  }

  async function withBusy(fn, opts = {}) {
    if (state.busy) return;
    state.busy = true;
    const title = opts.title || "Working…";
    const detail =
      opts.detail || "Please wait — synthesis and AI calls can take a while.";
    showBusy(title, detail);
    setStatus(title);
    try {
      await paintBusy();
      await fn();
    } catch (err) {
      const msg = String(err.message || err);
      setStatus(msg);
      if (state.tab === "finishing") setFinishStatus(msg);
    } finally {
      hideBusy();
      state.busy = false;
    }
  }

  function replaceBeat(updated) {
    const i = findGlobalIndex(updated.id);
    if (i >= 0) state.beats[i] = { ...state.beats[i], ...updated };
  }

  function parseDelivery() {
    syncDeliveryJsonFromControls();
    try {
      return JSON.parse($("deliveryText").value || "{}");
    } catch {
      throw new Error("Delivery JSON is invalid");
    }
  }

  async function savePatch({ quiet = false } = {}) {
    const beat = currentBeat();
    if (!beat) return;
    const beatId = beat.id;
    const delivery = parseDelivery();
    const data = await api(`/api/beats/${beatId}/patch`, {
      method: "POST",
      body: JSON.stringify({
        speaker_entity_key: $("speakerSelect").value,
        tts_ready_text: $("ttsText").value,
        tenor_mood_tone: $("moodInput").value,
        delivery_notes: delivery,
        acting: readActing(),
        pause_after_ms: Number($("pauseAfter").value || 0),
      }),
    });
    replaceBeat(data.beat);
    if (quiet) {
      const cur = currentBeat();
      if (cur && cur.id === data.beat.id) {
        $("speakerChip").textContent =
          data.beat.speaker?.canonical_name || data.beat.speaker_label || "?";
        $("moodChip").textContent = data.beat.tenor_mood_tone || "neutral";
        $("lineText").textContent =
          (data.beat.tts_ready_text || data.beat.raw_text || "").trim() || "(empty)";
        renderList();
      }
      setStatus("Auto-saved");
    } else {
      render();
      setStatus("Saved");
    }
  }

  function scheduleAutosave(delayMs = 450) {
    if (state.suppressAutosave || state.busy || state.tab !== "proof") return;
    if (state.autosaveTimer) clearTimeout(state.autosaveTimer);
    const seq = ++state.autosaveSeq;
    state.autosaveTimer = setTimeout(() => {
      state.autosaveTimer = null;
      if (seq !== state.autosaveSeq) return;
      if (state.suppressAutosave || state.busy) return;
      savePatch({ quiet: true }).catch((err) =>
        setStatus(String(err.message || err))
      );
    }, delayMs);
  }

  async function flushAutosave() {
    if (state.autosaveTimer) {
      clearTimeout(state.autosaveTimer);
      state.autosaveTimer = null;
    }
    state.autosaveSeq += 1;
    if (state.suppressAutosave || state.busy || state.tab !== "proof") return;
    try {
      await savePatch({ quiet: true });
    } catch (err) {
      setStatus(String(err.message || err));
    }
  }

  async function doResynth() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    setStatus("Re-synthesizing…");
    const data = await api(`/api/beats/${beat.id}/resynth`, {
      method: "POST",
      body: "{}",
    });
    replaceBeat(data.beat);
    render();
    setStatus("Re-synth done");
    player.play().catch(() => {});
  }

  async function doSplit() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    const ta = $("ttsText");
    const at = ta.selectionStart;
    if (at == null || at <= 0 || at >= ta.value.length) {
      throw new Error("Place the cursor inside the TTS text, then Split");
    }
    setStatus("Splitting…");
    const data = await api(`/api/beats/${beat.id}/split`, {
      method: "POST",
      body: JSON.stringify({ at }),
    });
    await loadJob();
    const keepId = data.left?.id || data.right?.id;
    if (keepId) {
      const vis = visibleBeats();
      const idx = vis.findIndex((b) => b.id === keepId);
      state.index = idx >= 0 ? idx : 0;
      render();
    }
    const dropped = (data.removed_ids || []).length;
    setStatus(
      dropped
        ? "Split — one side had nothing speakable left (only quotes or punctuation), so it was deleted."
        : "Split — set speakers if needed, then Re-synth both sides"
    );
  }

  // Matches the ~20-word beat target plus the splitter's slack; longer requests can exhaust
  // the speech server's memory.
  const MERGE_WARN_WORDS = 30;

  async function confirmMerge() {
    const beat = currentBeat();
    if (!beat) return false;
    const i = state.beats.findIndex((b) => b.id === beat.id);
    const next = i >= 0 ? state.beats[i + 1] : null;
    if (!next) return true;
    const spoken = (b) => (b.tts_ready_text || b.raw_text || "").trim();
    const words = wordCount(`${spoken(beat)} ${spoken(next)}`);
    if (words <= MERGE_WARN_WORDS) return true;
    const ok = await askDialog({
      title: "Merged beat would be long",
      html: `<p>These two beats together are <strong>${words} words</strong>. Beats are kept to about 20 words because one long request can use up the speech server's memory and crash it.</p>
        <p>If you merge anyway, synthesis breaks the beat into shorter requests and joins the audio, but those joins can sound less natural than two beats, and a long beat is slower to proof and re-synth.</p>
        <p>Keep them as two beats unless they really belong together (for example, one speaker mid-sentence).</p>`,
      okLabel: "Merge anyway",
      danger: true,
    });
    return Boolean(ok);
  }

  async function doMerge() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    setStatus("Merging…");
    const data = await api(`/api/beats/${beat.id}/merge`, {
      method: "POST",
      body: "{}",
    });
    await loadJob();
    const keepId = data.beat?.id;
    if (keepId) {
      const vis = visibleBeats();
      const idx = vis.findIndex((b) => b.id === keepId);
      state.index = idx >= 0 ? idx : 0;
      render();
    }
    setStatus("Merged — Re-synth this beat");
  }

  async function markOk() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    const data = await api(`/api/beats/${beat.id}/ok`, {
      method: "POST",
      body: JSON.stringify({ ok: true }),
    });
    replaceBeat(data.beat);
    const visBefore = visibleBeats();
    const atEnd = state.index >= visBefore.length - 1;
    render();
    if (!atEnd) goVis(1);
    else updateProgress();
  }

  async function aiRun(apply) {
    const beat = currentBeat();
    if (!beat) return;
    const instruction = $("aiInstruction").value.trim();
    if (!instruction) throw new Error("Write an instruction first");
    setStatus(apply ? "AI fixing…" : "AI preview…");
    const data = await api(`/api/beats/${beat.id}/agent`, {
      method: "POST",
      body: JSON.stringify({ instruction, apply, resynth: apply }),
    });
    $("aiPreview").textContent = JSON.stringify(data.patch || data, null, 2);
    if (apply && data.beat) {
      replaceBeat(data.beat);
      render();
      player.play().catch(() => {});
    }
    setStatus(apply ? "Applied" : "Preview ready");
  }

  function deliveryBrief(d) {
    const x = d || {};
    const flags = ["whisper", "shout", "hesitation"].filter((k) => x[k]);
    return [x.pace || "moderate", x.intensity || "medium", ...flags].join(" · ");
  }

  function dirConf(c) {
    return c ? `<span class="dir-conf dir-conf-${escapeAttr(c)}">${escapeHtml(c)}</span>` : "";
  }

  function renderDirResult() {
    const box = $("dirResult");
    const r = state.dirResult;
    if (!r) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const names = Object.fromEntries(state.cast.map((c) => [c.entity_key, c.canonical_name]));
    const nameOf = (k) => (k ? names[k] || k : "—");
    const cur = r.current || {};
    const prop = r.proposal;
    const rows = (r.spans || [])
      .map((s) => {
        const p = s.proposed;
        const prev = s.previous || {};
        const text = s.text.length > 140 ? `${s.text.slice(0, 140)}…` : s.text;
        return `<li>
          <q>${escapeHtml(text)}</q>
          <div class="dir-line"><span class="sub">first pass</span>
            ${escapeHtml(nameOf(prev.speaker || s.preparse?.speaker))} ${dirConf(prev.confidence)}
            ${prev.evidence ? `<span class="sub">“${escapeHtml(String(prev.evidence).replace(/^llm:/, ""))}”</span>` : ""}</div>
          <div class="dir-line"><span class="sub">now</span>
            ${
              p
                ? `<strong>${escapeHtml(p.speaker_name)}</strong> ${dirConf(p.confidence)}
                   <span class="sub">“${escapeHtml(p.evidence || "")}”</span>`
                : '<span class="run-error">no answer</span>'
            }</div>
        </li>`;
      })
      .join("");
    const changed = prop
      ? {
          speaker: (cur.speaker_entity_key || "") !== (prop.speaker_entity_key || ""),
          mood: (cur.tenor_mood_tone || "").trim().toLowerCase() !== (prop.tenor_mood_tone || "").trim().toLowerCase(),
          delivery: deliveryBrief(cur.delivery_notes) !== deliveryBrief(prop.delivery_notes),
        }
      : { speaker: false, mood: false, delivery: false };
    const lead = (r.spans || []).find((s) => s.proposed)?.proposed || null;
    const objections = [];
    if (changed.speaker) {
      objections.push(
        `<li><strong>Speaker:</strong> you have <em>${escapeHtml(nameOf(cur.speaker_entity_key))}</em>; the director thinks <em>${escapeHtml(
          nameOf(prop.speaker_entity_key)
        )}</em> is speaking ${dirConf(lead?.confidence)}</li>`
      );
    }
    if (changed.mood) {
      objections.push(
        `<li><strong>Mood:</strong> <em>${escapeHtml(cur.tenor_mood_tone || "neutral")}</em> → <em>${escapeHtml(prop.tenor_mood_tone)}</em></li>`
      );
    }
    if (changed.delivery) {
      objections.push(
        `<li><strong>Delivery:</strong> ${escapeHtml(deliveryBrief(cur.delivery_notes))} → ${escapeHtml(deliveryBrief(prop.delivery_notes))}</li>`
      );
    }
    const why = lead?.evidence
      ? `<p class="dir-why"><span class="sub">Director's reason:</span> “${escapeHtml(lead.evidence)}”</p>`
      : r.reasons_missing
        ? '<p class="hint warn">This suggestion is from an older audit that did not save the director\'s reasoning. Click “Re-run director” (or resume the story audit) to see why.</p>'
        : "";
    const summary = prop
      ? objections.length
        ? `<ul class="dir-objections">${objections.join("")}</ul>${why}`
        : `<p class="hint">The director agrees with what this beat already has.</p>${why}`
      : '<p class="hint warn">The director gave no usable answer for this beat.</p>';
    const pick = (field, label, curTxt, propTxt, defaultOn) =>
      changed[field]
        ? `<tr class="changed"><td><label class="check"><input type="checkbox" data-dir-take="${field}"${
            defaultOn ? " checked" : ""
          } /> ${label}</label></td><td>${escapeHtml(curTxt)}</td><td>${escapeHtml(propTxt)}</td></tr>`
        : `<tr><td>${label}</td><td>${escapeHtml(curTxt)}</td><td>${escapeHtml(propTxt)}</td></tr>`;
    const diff = prop
      ? `<table class="dir-diff">
          <tr><th>Take director's?</th><th>Yours</th><th>Director</th></tr>
          ${pick("speaker", "Speaker", nameOf(cur.speaker_entity_key), nameOf(prop.speaker_entity_key), false)}
          ${pick("mood", "Mood", cur.tenor_mood_tone || "neutral", prop.tenor_mood_tone, true)}
          ${pick("delivery", "Delivery", deliveryBrief(cur.delivery_notes), deliveryBrief(prop.delivery_notes), true)}
        </table>
        ${changed.speaker ? '<p class="hint">Speaker changes are unticked by default — tick it only if you agree.</p>' : ""}`
      : "";
    const anyChanged = changed.speaker || changed.mood || changed.delivery;
    box.innerHTML = `
      <div class="dir-head"><strong>Director's take${r.from_audit ? " · story audit" : ""}</strong>
        <span class="sub">${escapeHtml(r.model || "")}${r.note ? ` · hint: “${escapeHtml(r.note)}”` : ""}</span></div>
      ${summary}
      ${
        r.speakers_disagree
          ? '<p class="hint warn">The director gave different speakers for lines inside this beat. Taking its speaker uses the first line; split the beat to set the others separately.</p>'
          : ""
      }
      ${diff}
      <details class="dir-detail"><summary>Per-line detail</summary><ul class="dir-spans">${rows}</ul></details>
      <div class="row">
        <button type="button" id="btnDirApply" class="primary"${anyChanged ? "" : " disabled"}>Use ticked</button>
        <button type="button" id="btnDirApplySynth"${anyChanged ? "" : " disabled"}>Use ticked &amp; re-synth</button>
        <button type="button" id="btnDirDismiss">Keep mine</button>
      </div>`;
    box.hidden = false;
    $("btnDirApply").onclick = () =>
      withBusy(() => applyDirector(false), { title: "Applying director's take…" });
    $("btnDirApplySynth").onclick = () =>
      withBusy(() => applyDirector(true), {
        title: "Applying + re-synthesizing…",
        detail: "Saving the director's values, then calling IndexTTS for this line.",
      });
    $("btnDirDismiss").onclick = () => {
      const beatId = r.beat_id;
      state.dirResult = null;
      renderDirResult();
      keepMine(beatId)
        .then(() => setStatus("Kept your values — the director's suggestion is set aside for this beat."))
        .catch((err) => setStatus(String(err.message || err)));
    };
  }

  async function keepMine(beatId) {
    if (!beatId || !state.dirAudit?.beats?.[beatId]) return;
    state.dirAudit = await api("/api/director-audit/dismiss", {
      method: "POST",
      body: JSON.stringify({ beat_id: beatId, dismissed: true }),
    });
    render();
  }

  async function confirmDirectorReviewed(what) {
    const open = state.dirAudit?.any_diffs || 0;
    if (!open) return true;
    const spk = state.dirAudit?.speaker_diffs || 0;
    const ok = await askDialog({
      title: "Unreviewed director suggestions",
      html: `<p>${open} beat${open === 1 ? " has" : "s have"} director suggestions you haven't accepted or set aside${
        spk ? ` (${spk} about who is speaking)` : ""
      }.</p><p>${escapeHtml(what)} will use <strong>your current values</strong> for those beats. Review them on the Proof tab with the filter “Director: any difference”, or continue now.</p>`,
      okLabel: "Continue with my values",
    });
    return Boolean(ok);
  }

  async function runDirector() {
    const beat = currentBeat();
    if (!beat) return;
    await flushAutosave();
    state.dirResult = null;
    renderDirResult();
    setStatus("Asking the director…");
    const data = await api(`/api/beats/${beat.id}/redirect`, {
      method: "POST",
      body: JSON.stringify({ note: $("dirNote").value || "" }),
    });
    state.dirResult = data;
    renderDirResult();
    setStatus("Director's take ready — review it, then Apply.");
  }

  async function applyDirector(resynth) {
    const r = state.dirResult;
    const beat = currentBeat();
    if (!r?.proposal || !beat || beat.id !== r.beat_id) throw new Error("Re-run the director for this beat first");
    const take = {};
    for (const el of $("dirResult").querySelectorAll("input[data-dir-take]")) take[el.dataset.dirTake] = el.checked;
    const offered = Object.keys(take);
    if (!offered.some((k) => take[k])) throw new Error("Tick at least one field to take, or click Keep mine.");
    const key = r.proposal.speaker_entity_key;
    if (take.speaker && ![...$("speakerSelect").options].some((o) => o.value === key)) {
      throw new Error(`The director chose "${key}", which is not in this project's cast. Pick the speaker by hand.`);
    }
    state.suppressAutosave = true;
    if (take.speaker) $("speakerSelect").value = key;
    if (take.mood) $("moodInput").value = r.proposal.tenor_mood_tone || "";
    if (take.delivery) writeDeliveryControls(r.proposal.delivery_notes);
    state.suppressAutosave = false;
    await savePatch({ quiet: false });
    state.dirResult = null;
    renderDirResult();
    await loadDirectorAudit();
    if (offered.some((k) => !take[k])) await keepMine(r.beat_id);
    render();
    if (resynth) await doResynth();
    else setStatus("Director's take applied — Re-synth to hear it.");
  }

  function escapeHtml(s) {
    return String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }
  function escapeAttr(s) {
    return escapeHtml(s).replaceAll('"', "&quot;");
  }

  $("tabProjects").onclick = () => setTab("projects");
  $("tabProof").onclick = () => setTab("proof");
  $("tabVoices").onclick = () => setTab("voices");
  $("tabFinishing").onclick = () => setTab("finishing");
  $("tabPipeline").onclick = () => {
    setTab("pipeline");
    pollTasks();
  };

  $("projectSelect").addEventListener("change", (ev) => {
    const jobId = ev.target.value;
    withBusy(() => switchProject(jobId), {
      title: "Switching project…",
      detail: "Loading beats, cast, and voices for the selected project.",
    }).finally(() => renderProjects());
  });
  $("btnProjectsRefresh").onclick = () =>
    loadProjects().catch((err) => setStatus(String(err.message || err)));
  $("btnNewProject").onclick = () => {
    setTab("projects");
    $("ingestCard").scrollIntoView({ block: "center" });
    $("fileManuscript").focus();
    pollTasks();
  };
  $("btnProjectsReload").onclick = () => {
    loadProjects().catch((err) => setPipelineStatus(String(err.message || err)));
    loadRecentRuns().catch(() => {});
  };
  $("showArchived").addEventListener("change", (ev) => {
    state.showArchived = ev.target.checked;
    renderProjectsTable();
  });
  $("projectsTable").addEventListener("click", (ev) => {
    const act = ev.target.closest("button[data-act]");
    if (act) {
      act.closest("details").open = false;
      const jobId = act.dataset.job;
      const run = {
        rename: () => renameProject(jobId),
        archive: () => archiveProject(jobId, true),
        unarchive: () => archiveProject(jobId, false),
        delete: () => deleteProject(jobId),
      }[act.dataset.act];
      run().catch((err) => setPipelineStatus(String(err.message || err)));
      return;
    }
    const btn = ev.target.closest("button[data-open]");
    if (!btn) return;
    openProject(btn.dataset.job, btn.dataset.open).catch((err) =>
      setPipelineStatus(String(err.message || err))
    );
  });
  document.addEventListener("click", (ev) => {
    for (const d of document.querySelectorAll("details.row-menu[open]")) {
      if (!d.contains(ev.target)) d.open = false;
    }
  });
  for (const id of ["runHistory", "recentRuns"]) {
    $(id).addEventListener("click", (ev) => {
      const item = ev.target.closest("[data-run]");
      if (item) openRun(item.dataset.run);
    });
  }
  $("btnRunViewerClose").onclick = () => {
    $("runViewer").hidden = true;
  };
  $("runViewer").addEventListener("click", (ev) => {
    if (ev.target === $("runViewer")) $("runViewer").hidden = true;
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !$("runViewer").hidden) $("runViewer").hidden = true;
    if (ev.key === "Escape" && state.dialogClose) state.dialogClose();
  });
  $("btnIngest").onclick = () =>
    ingestManuscript().catch((err) => setPipelineStatus(String(err.message || err)));
  const taskButtons = {
    btnTaskResume: () => startTask("resume"),
    btnTaskAudit: () => startTask("director-audit", { redo: $("auditRedo").checked }),
    btnTaskActing: () =>
      startTask("direct-acting", { redo: $("actingRedo").checked, narration: $("actingNarration").checked }),
    btnTaskCast: () => startTask("cast-voices", { dry_run: $("castDryRun").checked }),
    btnTaskSynth: async () => {
      if (await confirmDirectorReviewed("Synthesis")) await startTask("synth");
    },
    btnTaskResynthAll: () => resynthEverything("Re-synthesis"),
    btnTaskMaster: () => startTask("master", { skip_proof: $("masterSkipProof").checked }),
  };
  for (const [id, run] of Object.entries(taskButtons)) {
    $(id).onclick = () => run().catch((err) => setPipelineStatus(String(err.message || err)));
  }
  const cancelRunningTask = () =>
    api("/api/tasks/cancel", { method: "POST", body: "{}" })
      .then(() => pollTasks())
      .catch((err) => setPipelineStatus(String(err.message || err)));
  $("btnTaskCancel").onclick = cancelRunningTask;
  $("btnBannerCancel").onclick = cancelRunningTask;
  $("btnBannerPipeline").onclick = () => {
    setTab("pipeline");
    pollTasks();
  };
  $("btnBannerDismiss").onclick = () => {
    state.bannerDismissedId = state.taskSeenId;
    $("taskBanner").hidden = true;
  };

  $("titleInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      withBusy(saveTitle, { title: "Saving title…" });
    }
  });
  $("titleInput").addEventListener("blur", () => {
    withBusy(saveTitle, { title: "Saving title…" }).catch(() => {});
  });

  $("btnGenScript").onclick = () =>
    withBusy(generateScript, { title: "Generating script…" });
  $("btnDownloadScript").onclick = () => downloadScript();
  $("btnBuildAudio").onclick = () =>
    resynthEverything("Build Audio").catch((err) =>
      setStatus(String(err.message || err))
    );
  $("btnBuildBook").onclick = () =>
    withBusy(buildAudiobook, {
      title: "Building audiobook MP3…",
      detail: "Assembling beats, loudnorm, then encoding book.mp3 (needs ffmpeg).",
    });
  $("btnDryPrev").onclick = () => stepDry(-1);
  $("btnDryNext").onclick = () => stepDry(1);
  $("btnDryPlay").onclick = () => playDryAt(state.dryIndex);
  $("btnDryPause").onclick = () => pauseDryRun();
  $("btnDryStop").onclick = () => stopDryRun();
  $("btnDryOpen").onclick = () => openDryInProof();
  $("btnDryResume").onclick = () => resumeDryRun();

  $("btnExportProject").onclick = () => downloadUrl("/api/export/project");
  $("btnExportVoices").onclick = () => downloadUrl("/api/export/voices");
  $("btnImportProject").onclick = () => $("fileImportProject").click();
  $("btnImportVoices").onclick = () => $("fileImportVoices").click();
  $("fileImportProject").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (!file) return;
    withBusy(
      async () => {
        const data = await uploadZip("/api/import/project", file);
        $("projectIoStatus").textContent = `Imported as ${data.job_id}`;
        await loadJob();
      },
      { title: "Importing project…", detail: "Unpacking archive into work/." }
    );
  });
  $("fileImportVoices").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (!file) return;
    withBusy(
      async () => {
        const data = await uploadZip("/api/import/voices", file);
        $("finishStatus").textContent = `Voices applied: ${(data.applied || []).join(", ") || "none"}`;
        if ((data.unmatched || []).length) {
          $("finishStatus").textContent += ` · unmatched: ${data.unmatched.join(", ")}`;
        }
        await loadJob();
      },
      { title: "Importing voices…", detail: "Applying cast voice settings by entity_key." }
    );
  });

  $("beatList").addEventListener("click", (ev) => {
    const li = ev.target.closest("li[data-vis]");
    if (!li) return;
    flushAutosave().then(() => {
      state.index = Number(li.dataset.vis);
      render();
    });
  });
  $("castList").addEventListener("input", (ev) => {
    if (!ev.target.matches('[data-spec="sample_line"]')) return;
    const words = wordCount(ev.target.value);
    const label = ev.target.closest("label")?.querySelector("[data-words]");
    if (label) label.textContent = `${words} words ≈ ${(words / 2.6).toFixed(0)} s spoken · aim for 10–15 s takes`;
  });
  $("castOverview").addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-jump]");
    if (chip) document.getElementById(`cast-${chip.dataset.jump}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("btnCastAllSpecs").onclick = () =>
    startTask("cast-voices", { dry_run: true, recompile: $("castRecompile").checked })
      .then(() => setVoicesStatus("Compiling casting specs for every unlocked slot (see Pipeline for the log)…"))
      .catch((err) => setVoicesStatus(String(err.message || err)));
  $("btnCastAllTakes").onclick = () =>
    startTask("cast-voices", { dry_run: false, recompile: $("castRecompile").checked })
      .then(() => setVoicesStatus("Rendering takes for every unlocked slot on the GPU (see Pipeline for the log)…"))
      .catch((err) => setVoicesStatus(String(err.message || err)));
  $("castList").addEventListener("click", (ev) => {
    const presetBtn = ev.target.closest("button[data-preset]");
    if (presetBtn) {
      const card = presetBtn.closest(".cast-card");
      if (card) applyPresetToCard(card, presetBtn.dataset.preset);
      return;
    }
    const btn = ev.target.closest("button[data-act]");
    if (!btn) return;
    const card = btn.closest(".cast-card");
    if (!card) return;
    const act = btn.dataset.act;
    if (act === "audition-ref") {
      const refPath = card.querySelector("[data-ref]")?.value || "";
      auditionRawClip(refPath, `${card.dataset.entity} primary`).catch((err) =>
        setStatus(String(err.message || err))
      );
    } else if (act === "audition-mood") {
      const mood = btn.dataset.mood || "";
      const selVal =
        card.querySelector(`[data-mood-ref="${CSS.escape(mood)}"]`)?.value || "";
      const chosen =
        selVal ||
        btn.dataset.disc ||
        card.querySelector(`[data-mood-ref="neutral"]`)?.value ||
        card.querySelector("[data-ref]")?.value ||
        "";
      auditionRawClip(chosen, `${card.dataset.entity} · ${mood}`).catch((err) =>
        setStatus(String(err.message || err))
      );
    } else if (act === "audition-take") {
      auditionRawClip(btn.dataset.path || "", `${card.dataset.entity} seed take`).catch((err) =>
        setStatus(String(err.message || err))
      );
    } else if (act === "compile") {
      const hasSpec = Boolean(card.querySelector("[data-spec]"));
      if (hasSpec && !window.confirm("Recompile with the casting LLM? This replaces any hand edits to the prompt and sample line.")) {
        return;
      }
      withBusy(
        async () => {
          await castingAction(card, "compile", { recompile: true });
          setVoicesStatus(`Casting spec compiled for ${card.dataset.entity} — review it, then render takes.`);
        },
        {
          title: "Compiling casting spec…",
          detail: "The casting LLM is reading this character's evidence and writing an acoustic spec.",
        }
      );
    } else if (act === "save-spec") {
      withBusy(
        async () => {
          const data = await castingAction(card, "spec", readSpecEdits(card));
          setVoicesStatus(
            data.changed
              ? `Spec saved${data.warnings?.length ? ` with ${data.warnings.length} warning(s)` : ""} — render new takes to hear it.`
              : "Spec unchanged."
          );
        },
        { title: "Saving casting spec…", detail: "Validating against the casting rules." }
      );
    } else if (act === "choose-take") {
      withBusy(
        async () => {
          const data = await castingAction(card, "choose-take", { path: btn.dataset.path || "" });
          setVoicesStatus(
            `Take ${data.take ?? ""} is now ${card.dataset.entity}'s voice (neutral.wav)` +
              (data.audio_changed ? " — Re-synth this slot to hear it in the book." : ".")
          );
        },
        { title: "Setting voice…", detail: "Copying the take to neutral.wav and assigning it." }
      );
    } else if (act === "regen-seed") {
      withBusy(() => regenerateSeed(card), {
        title: "Rendering VoiceDesign takes…",
        detail:
          "Compiling the casting prompt if needed, then rendering takes with Qwen3-TTS VoiceDesign (loads the model; can take a few minutes).",
      });
    } else if (act === "preview") {
      withBusy(() => previewCharacterVoice(card), {
        title: "Synthesizing mood preview…",
        detail: "Running IndexTTS with the selected mood’s reference clip and emotion controls.",
      });
    } else if (act === "save") {
      withBusy(() => saveCharacterVoice(card), {
        title: "Saving voice…",
        detail: "Updating voice profile, mood bank, and review YAML.",
      });
    } else if (act === "resynth") {
      const entity = card.dataset.entity;
      withBusy(() => resynthCharacterVoice(card), {
        title: `Re-synthesizing ${entity}…`,
        detail:
          "Saving slot params, then re-synthesizing only stale/changed beats for this cast slot.",
      });
    }
  });
  $("castList").addEventListener("change", (ev) => {
    const card = ev.target.closest(".cast-card");
    if (!card) return;
    if (ev.target.matches("[data-act-lock]")) {
      const locked = ev.target.checked;
      castingAction(card, "lock", { locked })
        .then(() =>
          setVoicesStatus(
            locked
              ? `${card.dataset.entity} locked — cast-voices will leave it alone.`
              : `${card.dataset.entity} unlocked.`
          )
        )
        .catch((err) => {
          ev.target.checked = !locked;
          setVoicesStatus(String(err.message || err));
        });
      return;
    }
    if (ev.target.matches("[data-emo]")) {
      const pin = card.querySelector("[data-pin-emo]");
      if (pin) pin.checked = true;
      return;
    }
    if (ev.target.matches("[data-baseline]")) {
      return;
    }
    if (ev.target.matches("[data-speed]")) {
      const speed = Number(ev.target.value);
      if (speed > 0) card.querySelector("[data-duration]").value = (1 / speed).toFixed(2);
      return;
    }
    if (ev.target.matches("[data-duration]")) {
      const duration = Number(ev.target.value);
      if (duration > 0) card.querySelector("[data-speed]").value = (1 / duration).toFixed(2);
    }
  });
  $("onlyUnproofed").addEventListener("change", (ev) => {
    setBeatFilter(ev.target.checked ? "unproofed" : "all");
  });
  $("beatFilter").addEventListener("change", (ev) => {
    setBeatFilter(ev.target.value);
  });

  ["delPace", "delIntensity", "delWhisper", "delShout", "delHesitation"].forEach((id) => {
    $(id).addEventListener("change", () => {
      syncDeliveryJsonFromControls();
      scheduleAutosave(200);
    });
  });
  $("deliveryText").addEventListener("change", () => {
    syncControlsFromDeliveryJson();
    scheduleAutosave(300);
  });
  $("deliveryText").addEventListener("blur", () => {
    syncControlsFromDeliveryJson();
    scheduleAutosave(150);
  });
  $("speakerSelect").addEventListener("change", () => scheduleAutosave(120));
  $("moodInput").addEventListener("input", () => scheduleAutosave(400));
  $("moodInput").addEventListener("change", () => scheduleAutosave(150));
  $("ttsText").addEventListener("input", () => scheduleAutosave(700));
  $("ttsText").addEventListener("blur", () => scheduleAutosave(100));
  $("pauseAfter").addEventListener("change", () => scheduleAutosave(200));
  $("actNote").addEventListener("input", () => scheduleAutosave(900));
  $("actNote").addEventListener("blur", () => scheduleAutosave(100));
  $("btnActAddMark").onclick = () => addMarkRow();
  $("btnActAsk").onclick = () =>
    withBusy(askActingCoach, {
      title: "Asking the acting coach…",
      detail: "The LLM is reading the scene and writing a performance note.",
    }).catch((err) => ($("actStatus").textContent = String(err.message || err)));
  $("btnActClear").onclick = () => {
    state.suppressAutosave = true;
    writeActingControls({ take: 0, coached: state.actCoached, source: "" });
    state.suppressAutosave = false;
    scheduleAutosave(100);
  };
  const stepTake = (d) => {
    state.actTake = Math.max(0, Number(state.actTake || 0) + d);
    $("actTakeNum").textContent = String(state.actTake + 1);
    scheduleAutosave(100);
  };
  const voiceErr = (err) => ($("actStatus").textContent = String(err.message || err));
  $("btnActTalk").onclick = () => toggleVoice("talk").catch(voiceErr);
  $("btnActSimulate").onclick = () => toggleVoice("simulate").catch(voiceErr);
  $("btnActDropSource").onclick = () => {
    state.actSource = "";
    $("actSourceRow").hidden = true;
    scheduleAutosave(100);
  };
  $("btnActPrevTake").onclick = () => stepTake(-1);
  $("btnActNextTake").onclick = () => stepTake(1);

  $("btnPrev").onclick = () => goVis(-1);
  $("btnNext").onclick = () => goVis(1);
  player.addEventListener("play", () => setIcon($("btnPlay"), "pause"));
  player.addEventListener("pause", () => setIcon($("btnPlay"), "play"));
  player.addEventListener("emptied", () => setIcon($("btnPlay"), "play"));
  $("btnDeliveryJson").onclick = () => {
    const row = $("deliveryJsonRow");
    row.hidden = !row.hidden;
    $("btnDeliveryJson").setAttribute("aria-expanded", String(!row.hidden));
    $("btnDeliveryJson").classList.toggle("on", !row.hidden);
  };
  $("btnPlay").onclick = () => {
    if (player.paused) player.play();
    else player.pause();
  };
  $("btnReplay").onclick = () => {
    player.currentTime = 0;
    player.play().catch(() => {});
  };
  $("btnOk").onclick = () => withBusy(markOk, { title: "Marking OK…" });
  $("btnSave").onclick = () =>
    withBusy(() => savePatch({ quiet: false }), { title: "Saving beat…" });
  $("btnResynth").onclick = () =>
    withBusy(doResynth, {
      title: "Re-synthesizing beat…",
      detail: "Saving delivery params, then calling IndexTTS for this line.",
    });
  $("btnPauseMark").onclick = () => {
    const ta = $("ttsText");
    const at = ta.selectionStart ?? ta.value.length;
    const before = ta.value.slice(0, at);
    const after = ta.value.slice(ta.selectionEnd ?? at);
    const joined = /‖\s*$/.test(before);
    const head = joined ? before.replace(/\s*$/, "") : before.replace(/\s*$/, " ");
    const tail = after.replace(/^\s*/, " ");
    ta.value = `${head}‖${tail}`.replace(/^ /, "");
    const caret = ta.value.length - tail.length;
    ta.focus();
    ta.setSelectionRange(caret, caret);
    ta.dispatchEvent(new Event("input", { bubbles: true }));
  };
  $("btnSplit").onclick = () => withBusy(doSplit, { title: "Splitting beat…" });
  $("btnMerge").onclick = async () => {
    if (await confirmMerge()) withBusy(doMerge, { title: "Merging beats…" });
  };
  $("btnDirRun").onclick = () =>
    withBusy(runDirector, {
      title: "Asking the director…",
      detail: "The director LLM is re-reading this line in context.",
    });
  const attribFail = (err) => setAttribStatus(String(err.message || err));
  $("tabAttrib").onclick = () => setTab("attrib");
  $("attribFilter").onchange = () => {
    state.attribFilter = $("attribFilter").value;
    state.attribSel.clear();
    renderAttrib();
  };
  $("btnAttribRun").onclick = () =>
    startTask("director-audit", { redo: $("attribRedo").checked })
      .then(() => setAttribStatus("Director is running over every dialogue line — rows fill in as it goes (progress at the top)."))
      .catch(attribFail);
  $("btnAttribApplyAll").onclick = async () => {
    try {
      const fields = applyFieldsChosen();
      if (!fields.length) throw new Error("Tick at least one of speaker, mood or delivery to apply.");
      const open = attribEntries().filter((r) => fields.some((f) => f in openDiffs(r))).length;
      const ok = await askDialog({
        title: "Apply the director's values",
        html: `<p>Write the director's <strong>${escapeHtml(fields.join(", "))}</strong> onto ${open} dialogue line${
          open === 1 ? "" : "s"
        } where it disagrees with the current value?</p><p>Lines where you chose “Keep mine” are left alone. Each changed line can be undone individually, and Mark OK is cleared on changed lines.</p>`,
        okLabel: "Apply",
      });
      if (ok) await attribApply(null, fields);
    } catch (err) {
      attribFail(err);
    }
  };
  $("btnAttribApplySel").onclick = () => attribApply([...state.attribSel], applyFieldsChosen()).catch(attribFail);
  $("btnAttribReviewSel").onclick = () =>
    attribReview([...state.attribSel], true)
      .then(() => setAttribStatus("Marked as reviewed."))
      .catch(attribFail);
  $("btnAttribKeepSel").onclick = async () => {
    try {
      const ids = [...state.attribSel].filter((id) => state.dirAudit?.beats?.[id] && !state.dirAudit.beats[id].error);
      for (const id of ids) {
        state.dirAudit = await api("/api/director-audit/dismiss", {
          method: "POST",
          body: JSON.stringify({ beat_id: id, dismissed: true }),
        });
      }
      render();
      setAttribStatus(`Kept your values on ${ids.length} line${ids.length === 1 ? "" : "s"}.`);
    } catch (err) {
      attribFail(err);
    }
  };
  $("attribSelAll").onchange = () => {
    const shown = attribVisible(attribEntries());
    if ($("attribSelAll").checked) shown.forEach((r) => state.attribSel.add(r.beat.id));
    else state.attribSel.clear();
    renderAttrib();
  };
  $("attribRows").addEventListener("change", (ev) => {
    const tr = ev.target.closest("tr[data-id]");
    if (!tr) return;
    const id = tr.dataset.id;
    if (ev.target.matches("input[data-sel]")) {
      if (ev.target.checked) state.attribSel.add(id);
      else state.attribSel.delete(id);
      renderAttrib();
    } else if (ev.target.matches("select[data-f=speaker]")) {
      attribPatch(id, { speaker_entity_key: ev.target.value }).catch(attribFail);
    } else if (ev.target.matches("input[data-f=mood]")) {
      attribPatch(id, { tenor_mood_tone: ev.target.value.trim() }).catch(attribFail);
    }
  });
  $("attribRows").addEventListener("click", (ev) => {
    const tr = ev.target.closest("tr[data-id]");
    if (!tr) return;
    const id = tr.dataset.id;
    const take = ev.target.closest("[data-take]");
    if (take) {
      attribApply([id], [take.dataset.take]).catch(attribFail);
      return;
    }
    const act = ev.target.closest("[data-act]")?.dataset.act;
    if (act === "review") {
      const reviewed = (state.dirAudit?.reviewed_ids || []).includes(id);
      attribReview([id], !reviewed).catch(attribFail);
    } else if (act === "undo") {
      api("/api/director-audit/revert", { method: "POST", body: JSON.stringify({ beat_id: id }) })
        .then(async (audit) => {
          state.dirAudit = audit;
          await refreshBeats();
          setAttribStatus("Restored your previous values on that line.");
        })
        .catch(attribFail);
    } else if (ev.target.closest("[data-open]")) {
      ev.preventDefault();
      setBeatFilter("all");
      const idx = visibleBeats().findIndex((b) => b.id === id);
      state.index = idx >= 0 ? idx : 0;
      setTab("proof");
      render();
    }
  });

  $("btnDirAuditStory").onclick = () =>
    startTask("director-audit", { redo: false })
      .then(() => setStatus("Director audit started in the background — watch progress at the top."))
      .catch((err) => setStatus(String(err.message || err)));
  $("btnAiPreview").onclick = () =>
    withBusy(() => aiRun(false), {
      title: "Ask AI preview…",
      detail: "Waiting on the local LLM for a suggested fix.",
    });
  $("btnAiApply").onclick = () =>
    withBusy(() => aiRun(true), {
      title: "Ask AI + re-synth…",
      detail: "Applying the LLM patch, then re-synthesizing this beat.",
    });
  $("btnFinish").onclick = () =>
    withBusy(
      async () => {
        await api("/api/complete", { method: "POST", body: "{}" });
        setStatus("Proof complete — you can master this job now.");
        await loadJob();
      },
      { title: "Finishing proof…" }
    );

  window.addEventListener("keydown", (ev) => {
    if (state.busy) {
      if (["Space", "ArrowLeft", "ArrowRight"].includes(ev.code) || ev.key.toLowerCase() === "o") {
        ev.preventDefault();
      }
      return;
    }
    if (ev.target.matches("input, textarea, select")) return;
    if (!$("dialog").hidden || !$("runViewer").hidden) return;
    if (state.tab === "finishing") {
      if (ev.code === "ArrowLeft") {
        ev.preventDefault();
        stepDry(-1);
      } else if (ev.code === "ArrowRight") {
        ev.preventDefault();
        stepDry(1);
      } else if (ev.code === "Space") {
        ev.preventDefault();
        if (state.dryPlaying) pauseDryRun();
        else resumeDryRun();
      }
      return;
    }
    if (state.tab !== "proof") return;
    if (ev.code === "Space") {
      ev.preventDefault();
      $("btnPlay").click();
    } else if (ev.code === "ArrowLeft") goVis(-1);
    else if (ev.code === "ArrowRight") goVis(1);
    else if (ev.key.toLowerCase() === "o") withBusy(markOk, { title: "Marking OK…" });
  });

  withBusy(
    async () => {
      await loadProjects();
      if (state.activeJob) {
        await loadJob();
      } else {
        clearJobState();
        render();
      }
      setTab("projects");
      await Promise.all([loadRuns(), loadRecentRuns()]).catch(() => {});
    },
    { title: "Loading projects…", detail: "Reading projects, beats and voice library." }
  )
    .catch((err) => setStatus(String(err.message || err)))
    .finally(() => pollTasks());
})();
