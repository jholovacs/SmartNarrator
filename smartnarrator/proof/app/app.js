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
    activeJob: null,
    workDir: "",
    taskTimer: null,
    taskSeenId: null,
    taskSeenStatus: null,
  };

  const $ = (id) => document.getElementById(id);
  const player = $("player");
  const dryPlayer = $("dryPlayer");

  function setFinishStatus(msg) {
    const el = $("finishStatus");
    if (el) el.textContent = msg || "";
  }

  function setStatus(msg) {
    $("statusMsg").textContent = msg || "";
    if (state.tab === "finishing") setFinishStatus(msg);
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

  function visibleBeats() {
    if (!state.onlyUnproofed) return state.beats;
    return state.beats.filter((b) => !b.empty && !b.proof_ok);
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
    $("viewProof").hidden = name !== "proof";
    $("viewVoices").hidden = name !== "voices";
    $("viewFinishing").hidden = name !== "finishing";
    $("viewPipeline").hidden = name !== "pipeline";
    for (const [id, tab] of [
      ["tabProof", "proof"],
      ["tabVoices", "voices"],
      ["tabFinishing", "finishing"],
      ["tabPipeline", "pipeline"],
    ]) {
      const on = name === tab;
      $(id).classList.toggle("active", on);
      $(id).setAttribute("aria-selected", on ? "true" : "false");
    }
    if (name === "finishing") updateFinishingPanel();
    if (name !== "finishing") stopDryRun({ keepIndex: true });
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
      $("dryNowPlaying").textContent = dry.length
        ? "—"
        : "No beat audio yet — Build Audio first.";
      return;
    }
    const speaker =
      beat.speaker?.canonical_name || beat.speaker_label || beat.beat_type || "?";
    const preview = (beat.tts_ready_text || beat.raw_text || "").trim().slice(0, 100);
    $("dryNowPlaying").textContent = `#${state.dryIndex + 1}/${dry.length} · ${speaker} — ${preview}`;
  }

  function refOptions(selectedPath, placeholder = "— choose reference —") {
    const refs = state.voices.references || [];
    const norm = (p) => (p || "").replace(/\\/g, "/").toLowerCase();
    const sel = norm(selectedPath);
    let html = `<option value="">${escapeHtml(placeholder)}</option>`;
    for (const r of refs) {
      const rNorm = norm(r.path);
      const selected =
        sel &&
        (rNorm === sel ||
          (!sel.includes("/") && rNorm.endsWith("/" + sel)))
          ? " selected"
          : "";
      html += `<option value="${escapeAttr(r.path)}"${selected}>${escapeHtml(
        r.label
      )}</option>`;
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
    const rows = buckets
      .map((mood) => {
        const expVal = explicit[mood] || "";
        const discVal = discovered[mood] || "";
        const autoLabel = discVal
          ? `auto: ${discVal.split(/[/\\]/).slice(-2).join("/")}`
          : "— fallback to neutral / primary —";
        return `<div class="mood-slot">
          <label>${escapeHtml(mood)}${discVal && !expVal ? ' <span class="sub">(auto)</span>' : ""}
            <div class="ref-row">
              <select data-mood-ref="${escapeAttr(mood)}">${refOptions(expVal, autoLabel)}</select>
              <button type="button" class="icon-btn" data-act="audition-mood" data-mood="${escapeAttr(
                mood
              )}" data-disc="${escapeAttr(discVal)}" title="Play raw ${escapeAttr(mood)} clip">▶</button>
            </div>
          </label>
        </div>`;
      })
      .join("");
    return `<details class="mood-bank"${count > 0 ? " open" : ""}>
      <summary>Mood reference bank (${count} active · optional per-mood WAVs)</summary>
      <p class="hint">Assign mood clips or drop files in <code>voices/&lt;slot_slug&gt;/&lt;mood&gt;.wav</code>. Unassigned moods fall back to <code>neutral</code> or the primary clip.</p>
      <div class="mood-bank-grid">${rows}</div>
    </details>`;
  }

  function castingControls(c) {
    const cast = c.casting;
    if (!cast) {
      return `<details class="mood-bank casting">
      <summary>AI voice casting (not run yet)</summary>
      <p class="hint">Run <code>smartnarrator cast-voices --job &lt;job_id&gt; --dry-run</code> to compile a VoiceDesign prompt, or generate seed takes now.</p>
      <div class="row"><button type="button" data-act="regen-seed">Generate seed takes</button></div>
    </details>`;
    }
    const takes = (cast.takes || [])
      .map((t) => {
        const secs = t.duration_ms ? ` · ${(t.duration_ms / 1000).toFixed(1)}s` : "";
        return `<button type="button" class="icon-btn" data-act="audition-take" data-path="${escapeAttr(
          t.path
        )}" title="${escapeAttr(t.warning || `seed ${t.seed}`)}">▶ take ${escapeHtml(
          String(t.take)
        )}${escapeHtml(secs)}${t.warning ? " ⚠" : ""}</button>`;
      })
      .join(" ");
    return `<details class="mood-bank casting"${cast.takes && cast.takes.length ? " open" : ""}>
      <summary>AI voice casting · ${escapeHtml(cast.slot_slug)}${cast.locked ? " (locked)" : ""}</summary>
      <p class="hint"><strong>VoiceDesign prompt:</strong> ${escapeHtml(cast.voice_design_prompt || "—")}</p>
      <p class="hint"><strong>Sample line:</strong> ${escapeHtml(cast.sample_line || "—")}</p>
      <p class="hint">Edit <code>${escapeHtml(cast.casting_path)}</code> to refine. Takes appear under <code>candidates/</code> in the clip pickers above.</p>
      <div class="row">${takes || '<span class="sub">No takes yet.</span>'}</div>
      <div class="row"><button type="button" data-act="regen-seed"${
        cast.locked ? " disabled" : ""
      }>Regenerate seed takes</button></div>
    </details>`;
  }

  async function regenerateSeed(card) {
    const entity = card.dataset.entity;
    setStatus(`Generating VoiceDesign seed takes for ${entity}…`);
    const data = await api(`/api/cast/${encodeURIComponent(entity)}/regenerate-seed`, {
      method: "POST",
      body: JSON.stringify({ takes: 3 }),
    });
    await loadJob();
    const slot = (data.slots || [])[0] || {};
    const promo = slot.promotion || {};
    setStatus(
      `Seed takes ready for ${entity}` +
        (promo.promoted ? " · take 1 promoted to neutral.wav" : "")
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
    const box = $("castList");
    box.innerHTML = state.cast
      .map((c) => {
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
        return `<div class="cast-card" data-entity="${escapeAttr(
          c.entity_key
        )}" data-narrator="${c.is_narrator ? "1" : "0"}">
          <header>
            <strong>${escapeHtml(c.canonical_name)}${
          c.is_narrator ? ' <span class="sub">(narrator slot)</span>' : ""
        }</strong>
            <span class="sub">${escapeHtml(c.entity_key)} · v${escapeHtml(
              String(c.voice_version ?? "?")
            )} · ${escapeHtml(c.voice_engine || "—")}</span>
          </header>
          <label>Profile name
            <input type="text" data-name value="${escapeAttr(c.voice_name || c.canonical_name || "")}" />
          </label>
          <label>Primary reference clip (fallback)
            <div class="ref-row">
              <select data-ref>${refOptions(c.reference_audio_path)}</select>
              <button type="button" class="icon-btn" data-act="audition-ref" title="Play primary reference clip">▶</button>
            </div>
          </label>
          ${moodBankControls(c)}
          ${castingControls(c)}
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
                    const selected =
                      (c.emotion_baseline || "calm").toLowerCase() === k ? " selected" : "";
                    return `<option value="${k}"${selected}>${k}</option>`;
                  })
                  .join("")}
              </select>
            </label>
            <label class="hint">Pitch
              <input type="number" data-pitch value="0" disabled title="IndexTTS has no pitch control" />
              <span class="sub">Not supported by IndexTTS — change the reference clip</span>
            </label>
          </div>
          <label class="check">
            <input type="checkbox" data-pin-emo${pinnedEmo ? " checked" : ""} />
            Pin static emotion vector (leave unchecked for dynamic per-beat mood &amp; bank routing)
          </label>
          <div class="preset-row">
            ${Object.keys(EMO_PRESETS)
              .map(
                (k) =>
                  `<button type="button" data-preset="${k}">${escapeHtml(k)}</button>`
              )
              .join("")}
          </div>
          <div class="emo-grid">${emoInputs(params)}</div>
          <p class="hint">Narration and dialogue slots use independent profiles — saving or re-synthesizing one never overwrites another.</p>
          <div class="preview-row">
            <label>Preview mood
              <select data-preview-mood>
                ${buckets
                  .map(
                    (m) =>
                      `<option value="${escapeAttr(m)}"${
                        m === defaultPreviewMood ? " selected" : ""
                      }>${escapeHtml(m)}</option>`
                  )
                  .join("")}
              </select>
            </label>
            <label>Preview line
              <input type="text" data-preview-text placeholder="How do we test it? I ask quietly…" />
            </label>
          </div>
          <div class="row">
            <button type="button" data-act="preview">Preview mood</button>
            <button type="button" data-act="save" class="primary">Save voice</button>
            <button type="button" data-act="resynth">Re-synth character</button>
          </div>
        </div>`;
      })
      .join("");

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

  function renderList() {
    const vis = visibleBeats();
    const cur = currentBeat();
    const list = $("beatList");
    list.innerHTML = vis
      .map((b, i) => {
        const text = (b.tts_ready_text || b.raw_text || "").replace(/\s+/g, " ").trim();
        const active = cur && b.id === cur.id ? "active" : "";
        const ok = b.proof_ok ? "ok" : "";
        return `<li class="${active} ${ok}" data-id="${escapeAttr(b.id)}" data-vis="${i}">
          <span class="idx">${i + 1}</span>
          <span class="mark">${b.proof_ok ? "✓" : "·"}</span>
          <span class="preview">${escapeHtml(text.slice(0, 90) || "(empty)")}</span>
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
    state.suppressAutosave = true;
    $("beatType").textContent = beat.beat_type || "";
    $("speakerChip").textContent = beat.speaker?.canonical_name || beat.speaker_label || "?";
    $("moodChip").textContent = beat.tenor_mood_tone || "neutral";
    $("lineText").textContent = (beat.tts_ready_text || beat.raw_text || "").trim() || "(empty)";
    fillSourceContext(beat);
    $("ttsText").value = beat.tts_ready_text ?? beat.raw_text ?? "";
    $("moodInput").value = beat.tenor_mood_tone || "";
    writeDeliveryControls(beat.delivery_notes || {});
    $("pauseAfter").value = String(beat.pause_after_ms ?? 0);
    if (beat.speaker?.entity_key) $("speakerSelect").value = beat.speaker.entity_key;
    const bust = beat.content_hash || Date.now();
    player.src = beat.has_audio ? `/api/beats/${beat.id}/audio?h=${encodeURIComponent(bust)}` : "";
    state.suppressAutosave = false;
  }

  function render() {
    updateProgress();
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
    state.index = 0;
    state.scriptText = "";
    $("scriptPreview").textContent = "Generate a script to preview it here.";
    $("buildAudioStatus").textContent = "";
    $("buildBookStatus").textContent = "";
    $("linkAudiobook").hidden = true;
    $("titleInput").value = "";
    setFinishStatus("");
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
    const [data, voices] = await Promise.all([api("/api/job"), api("/api/voices")]);
    state.job = data;
    state.beats = data.beats || [];
    state.cast = data.cast || voices.cast || [];
    state.voices = {
      profiles: voices.profiles || [],
      references: voices.references || [],
      mood_buckets: voices.mood_buckets || DEFAULT_MOOD_BUCKETS,
      banks: voices.banks || {},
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
      for (const p of state.projects) {
        const opt = document.createElement("option");
        opt.value = p.job_id;
        opt.textContent = `${p.title || "Untitled"} — ${projectProgress(p)} — ${p.job_id}`;
        opt.title = p.job_id;
        sel.appendChild(opt);
      }
      sel.value = state.activeJob || "";
    }
    $("emptyState").hidden = state.projects.length > 0;
    $("workDirLabel").textContent = state.workDir || "work/";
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
  }

  // ---------------------------------------------------------------- CLI tasks

  function setPipelineStatus(msg) {
    $("pipelineStatus").textContent = msg || "";
  }

  function renderTask(data) {
    const t = data.current;
    const running = Boolean(data.running);
    $("taskDot").hidden = !running;
    $("btnTaskCancel").disabled = !running;
    for (const id of ["btnTaskResume", "btnTaskCast", "btnTaskSynth", "btnTaskMaster"]) {
      $(id).disabled = running || !state.activeJob;
    }
    $("btnIngest").disabled = running;
    const label = $("taskLabel");
    label.classList.remove("task-failed", "task-ok");
    if (!t) {
      label.textContent = "Idle";
      $("taskCommand").textContent = "";
    } else {
      const when = t.ended_at ? ` · ended ${t.ended_at}` : ` · started ${t.started_at}`;
      const code = t.returncode === null || t.returncode === undefined ? "" : ` (exit ${t.returncode})`;
      label.textContent = `${t.action}: ${t.status}${code}${when}`;
      if (t.status === "failed" || t.status === "cancelled") label.classList.add("task-failed");
      if (t.status === "succeeded") label.classList.add("task-ok");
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
    if (t.action === "ingest") {
      if (t.status === "succeeded" && t.result_job_id) {
        setPipelineStatus(`Ingested project ${t.result_job_id}. Next: Resume analysis.`);
        clearJobState();
        await loadJob();
      } else {
        setPipelineStatus("Ingest did not finish — see the log above.");
      }
      return;
    }
    if (t.job_id && t.job_id === state.activeJob && !state.busy) {
      await loadJob();
    }
    setPipelineStatus(
      t.status === "succeeded" ? `${t.action} finished.` : `${t.action} ${t.status} — see the log above.`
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
      }
    }
    if (data.running) state.taskTimer = setTimeout(pollTasks, 1500);
  }

  async function startTask(action, options = {}) {
    const data = await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ action, options }),
    });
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

  async function buildAudio() {
    const data = await api("/api/build-audio", { method: "POST", body: "{}" });
    $("buildAudioStatus").textContent = `Built · processed ${data.processed || 0}, purged ${
      data.deleted_nonspeech || 0
    }`;
    await loadJob();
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
        emo_alpha: Number(card.querySelector("[data-emo-alpha]").value),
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
    const previewMood =
      card.querySelector("[data-preview-mood]")?.value ||
      (body.is_narrator ? "calm" : "neutral");
    const deliveryNotes =
      previewMood === "whisper"
        ? { whisper: true, intensity: "low", pace: "slow" }
        : previewMood === "angry" || previewMood === "urgent"
          ? { intensity: "high", pace: previewMood === "urgent" ? "fast" : "moderate" }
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
        engine_params: body.engine_params,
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
    const notes = (data.notes || []).join("\n");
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
    const leftId = data.left?.id;
    if (leftId) {
      const vis = visibleBeats();
      const idx = vis.findIndex((b) => b.id === leftId);
      state.index = idx >= 0 ? idx : 0;
      render();
    }
    setStatus("Split — set speakers if needed, then Re-synth both sides");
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

  function escapeHtml(s) {
    return String(s)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }
  function escapeAttr(s) {
    return escapeHtml(s).replaceAll('"', "&quot;");
  }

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
    setTab("pipeline");
    $("fileManuscript").focus();
    pollTasks();
  };
  $("btnIngest").onclick = () =>
    ingestManuscript().catch((err) => setPipelineStatus(String(err.message || err)));
  const taskButtons = {
    btnTaskResume: () => startTask("resume"),
    btnTaskCast: () => startTask("cast-voices", { dry_run: $("castDryRun").checked }),
    btnTaskSynth: () => startTask("synth"),
    btnTaskMaster: () => startTask("master", { skip_proof: $("masterSkipProof").checked }),
  };
  for (const [id, run] of Object.entries(taskButtons)) {
    $(id).onclick = () => run().catch((err) => setPipelineStatus(String(err.message || err)));
  }
  $("btnTaskCancel").onclick = () =>
    api("/api/tasks/cancel", { method: "POST", body: "{}" })
      .then(() => pollTasks())
      .catch((err) => setPipelineStatus(String(err.message || err)));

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
    withBusy(buildAudio, {
      title: "Building audio…",
      detail: "Force re-synthesizing all speakable beats via IndexTTS.",
    });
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
    } else if (act === "regen-seed") {
      withBusy(() => regenerateSeed(card), {
        title: "Generating VoiceDesign seed takes…",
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
    state.onlyUnproofed = ev.target.checked;
    state.index = 0;
    render();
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

  $("btnPrev").onclick = () => goVis(-1);
  $("btnNext").onclick = () => goVis(1);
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
  $("btnSplit").onclick = () => withBusy(doSplit, { title: "Splitting beat…" });
  $("btnMerge").onclick = () => withBusy(doMerge, { title: "Merging beats…" });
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
      if (!state.activeJob) {
        clearJobState();
        render();
        setTab("pipeline");
        return;
      }
      await loadJob();
    },
    { title: "Loading project…", detail: "Reading projects, beats and voice library." }
  )
    .catch((err) => setStatus(String(err.message || err)))
    .finally(() => pollTasks());
})();
