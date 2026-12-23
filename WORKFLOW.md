# Making an audiobook with SmartNarrator

This guide walks one story from a text file to a finished audiobook in **Proof Studio**, the browser app started by `make run` (<http://127.0.0.1:8765/>). Each step also names the equivalent CLI command for scripting.

Before you start, set up the tools and servers in [PREREQUISITES.md](PREREQUISITES.md). [README.md](README.md) has the command reference and configuration details.

**Steps:**

1. [Ingest the story](#1-ingest-the-story)
2. [Analyze it](#2-analyze-it)
3. [Check the characters](#3-check-the-characters)
4. [Edit beats](#4-edit-beats)
5. [Attribute beats for voice generation](#5-attribute-beats-for-voice-generation)
6. [Create and edit voices](#6-create-and-edit-voices)
7. [Preview the segments](#7-preview-the-segments)
8. [Sign off and build the audiobook](#8-sign-off-and-build-the-audiobook)

## How it fits together

| Step | Where in Proof Studio | CLI |
| --- | --- | --- |
| 1. Ingest | **Projects** → *New project · Ingest manuscript* | `smartnarrator ingest FILE` |
| 2. Analyze | **Pipeline** → *Resume analysis* | `smartnarrator resume JOB` |
| 3. Characters | Review YAML (`characters.yaml`) | `export-review` / `import-review` |
| 4. Edit beats | **Proof** → *Beat* panel | — |
| 5. Attribute | **Attribution** (whole story); **Proof** → *Director* (one beat) | `smartnarrator director-audit JOB` |
| 6. Voices | **Voices** | `smartnarrator cast-voices --job JOB` |
| 7. Preview | **Proof** → *Play*; **Finishing** → *Dry Run* | `smartnarrator synth JOB` |
| 8. Sign off & build | **Proof** → *Mark OK*; **Finishing** → *Build Audio*, *Build Audiobook* | `smartnarrator master JOB` |

Long jobs (analysis, casting, synthesis, the Director audit) run in the background, one at a time. While a job runs, a progress bar across the top of the studio shows the current step and an estimated time remaining. The **Pipeline** tab keeps the full log and a run history for each project.

### Terms used below

- **Beat**: the smallest unit of the book, which is one narration passage or one line of dialogue. Each beat has a speaker, the text to speak, a mood, and delivery settings, and gets its own audio clip.
- **Cast slot**: one voice to design. Narration and dialogue are separate slots even for the same character, so *Jenny (narration)* and *Jenny (dialogue)* can sound different.
- **Director**: an LLM pass that re-reads dialogue in context and proposes who is speaking and how. It never changes a beat until you accept its suggestion.
- **Locked** (beat or character): a later analysis re-run won't overwrite it. It does **not** mean anyone reviewed it; analysis locks beats automatically.
- **Mark OK**: your sign-off that a beat is correct and sounds right. This is the gate for building audio.

## 1. Ingest the story

On **Projects**, use *New project · Ingest manuscript*: choose a `.txt`, `.md` or `.epub` file, optionally give it a title, and click **Ingest**. The new project appears in *All projects*. Click **Open** to make it the active project for the other tabs.

- Ingesting the exact same file again reopens the existing project instead of creating a duplicate.
- Each project lives in `work/<job_id>/`. The **⋯** menu on a project row renames, archives or deletes it.

## 2. Analyze it

On **Pipeline**, click **Resume analysis**. The LLM reads the story in chunks:

- **Pass 1** finds the characters and their aliases ("Jenny", "I", "she").
- **Pass 2** splits each chunk into beats and assigns a speaker, mood and delivery to each beat.

Analysis is resumable. If it stops or fails, click **Resume analysis** again and it continues from the next unfinished chunk. When it finishes, the project's stage becomes *awaiting review*.

## 3. Check the characters

The cast comes from Pass 1. On **Voices**, the row of slot chips at the top shows each character, its slot type and how many beats it speaks. On **Proof**, the *Speaker* list in the Beat panel shows the same cast.

Watch for these problems:

- **Duplicates**: the same person found twice, e.g. "Sylvester" and "Syl".
- **Pseudo-characters**: entries such as "Unknown", "he" or "I" that are really an alias of a named character.
- **Missing narrator settings**: the narrator should have `is_narrator: true`.

To fix characters, export the review bundle, edit it, and import it back:

```bash
uv run smartnarrator export-review <job_id>
# edit work/<job_id>/review/characters.yaml: merge aliases into the right
# character, set canonical_name / gender / age_bracket / vocal_traits
uv run smartnarrator import-review <job_id>
```

For individual lines, it's usually quicker to correct the speaker on the beat itself (step 5).

## 4. Edit beats

Open **Proof**. The left rail lists every beat. Use the filter above it to show *Unproofed only* or the beats where the Director disagrees with you. The centre shows the beat's surrounding manuscript text and the *Spoken / TTS* text that will actually be read aloud.

In the **Beat** panel on the right:

- **TTS text**: what the voice engine reads. Fix pronunciation (spell names phonetically), drop stray punctuation, or trim text that shouldn't be spoken. The manuscript is never changed.
- **Split at cursor**: place the caret in the TTS text and split the beat in two. Use it when narration and dialogue, or two speakers, ended up in one beat.
- **Merge with next**: join this beat with the following one. If the result would be over 30 words, a warning asks you to confirm, because long beats are what crash the speech server (see below).
- **Pause after (ms)**: extra silence after the beat, such as a dramatic pause or a scene break.

Edits save automatically. After a split or merge, check the speaker on both resulting beats.

Analysis keeps beats short: a paragraph longer than about 20 words becomes several beats of whole sentences, because a single long request can exhaust the speech server's memory. A sentence is only broken (at commas, semicolons or dashes) when it is long on its own. For projects analyzed before this existed, run it once (it keeps speaker, mood, delivery and pronunciation edits, and queues the new pieces for re-synthesis):

```bash
smartnarrator split-long-beats <job_id> --dry-run   # report only
smartnarrator split-long-beats <job_id>             # optional: --max-words 25
```

Beats also never begin or end on whitespace or quotation marks, and a beat with nothing speakable left is deleted. New analysis does this automatically; for an older project run `smartnarrator trim-beats <job_id>` (also has `--dry-run`).

## 5. Attribute beats for voice generation

Each beat needs the right **speaker**, **mood** and **delivery**, because those choose the voice and how it performs the line.

- **Speaker**: which cast slot voices the beat.
- **Mood / tone**: free text such as *calm*, *tense* or *amused*. It picks the matching mood clip for the voice and steers the emotion.
- **Delivery**: *Pace* (slow, moderate, fast), *Intensity* (low, medium, high), and *Whisper*, *Shout* and *Hesitation* toggles.

### Acting direction (optional, for natural inflection)

Mood and delivery tags only colour a voice. They cannot make a resigned question *fall* instead of rise, or put the weight on the right syllable. Acting direction can. Per dialogue beat it holds:

- a **performance note**: the subtext and the pitch shape, in plain words ("bitter, tired resignation; flat and low, the ending falls like a sigh");
- **stress marks**: the exact word, phrase or syllable that carries weight, and how: `stress`, `rise`, `drop` (capitalized for the acting model only), or `punch`, `drain`, `collapse` (also reshape loudness, pitch and length on that word in the finished audio);
- a **take**: another random read of the same direction. A take you like always re-renders the same way.

A beat with direction is acted by Qwen3-TTS from the note, converted into the character's voice, and the marks are applied. Beats without direction render as before. Turn it on with `tts.acting: true` (needs the VoiceDesign server, and the IndexTTS server updated and restarted so it has `/perform`).

1. Pipeline tab → **Direct acting**: the acting coach (an LLM; set `acting.model_name` to your strongest model) reads each dialogue line in its scene and writes the note and marks. Lines that already have direction are skipped unless you tick *redo acting*.
2. Proof tab → **Acting**: edit the note and marks, **Ask coach** for one line (the Hint box above it is passed along), step **Take** if the read is wrong, then **Re-synth**.

Narration can be coached too (tick *include narration*, or **Ask coach** on a narration beat). The narrator is biased hard toward calm and neutral: the coach rates how dramatic each moment is (0 ordinary to 3 a story peak) and only lines rated 2 or more get direction, always understated (quieter, slower, a held pause, a falling ending; never performed like dialogue). A Hint always gets direction. Lines the coach looked at and left plain are remembered, so the next run skips them; Mark OK is only cleared on lines whose direction changed.

**Voice commands** (Proof tab → Acting; the browser asks for the microphone once). Click a button to start recording and click it again to send:

- **Talk to director**: say what to change ("more bitter, and hit 'test' hard"). The instruction is transcribed (Whisper on the IndexTTS machine), the coach revises the current note and marks to match while keeping the rest, and the line is re-synthesized and played.
- **Read it yourself**: read the line the way it should sound. Your pitch, loudness, timing, pauses and ending are measured, the coach writes direction that reproduces that reading, and you get two takes in the character's voice next to your recording: **Acted** (the acting model performing the derived direction) and **Your read, in voice** (your recording itself converted to the character's voice). **Accept** one: it becomes the line's audio, the line is marked OK, and the derived direction is saved with it. Accepting your read keeps the recording (`work/<job>/performances/`), so later re-renders use it too; **Use the acted read instead** drops it.

Voice commands need acting on and both engines running (`make serve-engines`; see [PREREQUISITES.md](PREREQUISITES.md#speech-engines-real-voices)). Speech-to-text runs on the IndexTTS server's device; `make setup-engines` downloads its model (`openai/whisper-large-v3-turbo`; set `WHISPER_MODEL` for another). If `make check` says the IndexTTS server is older than this repo, restart it.

Direction is optional and per beat; clearing it returns the beat to plain IndexTTS. Splitting a beat gives the second half the same direction; marks whose words are no longer in the text are ignored.

### Attributing the whole story at once (Attribution tab)

Once the beats are split correctly, use the **Attribution** tab rather than going beat by beat:

1. **Run director on all dialogue.** The Director reads every dialogue line in context in the background, and rows fill in as it goes. A run can be resumed: lines already done are skipped unless you tick *redo beats already done*.
2. **Apply its values in bulk.** Tick which fields to take (*speaker*, *mood*, *delivery*), then click **to every disagreement**, or select rows and click **to selected**. Only fields that actually differ are written.
   - Lines where you chose *Keep mine* are left alone.
   - Each changed line shows **applied: …** with an **undo** link that restores what you had.
   - Speaker starts unticked, because speaker is the Director's least reliable call.
3. **Verify, line by line.** The default filter, *Not yet reviewed*, lists every dialogue line you haven't signed off. In each row:
   - Correct the speaker or mood right in the table; changes save immediately. Delivery is shown as a summary and is edited on the Proof tab.
   - Wherever the Director still disagrees, a dashed **→ suggestion** button sits under the field. Click it to take that one value.
   - Read the Director's reason in the right-hand column.
   - Click **✓ Reviewed** when the line is right. It then drops out of the list.
4. Use the other filters to focus: *Director disagrees*, *Director disagrees on speaker*, *Changed by the director*, *Reviewed*, *All dialogue*. Click any line's text to open it on the Proof tab.

*Reviewed* records that the attribution is correct; **Mark OK** on the Proof tab is the separate sign-off that the audio sounds right. Narration beats are always voiced by the narrator, so they don't appear here.

### Fixing a single beat

To fix one beat by hand on the **Proof** tab, change the fields and click **Re-synth** to hear the result. **Ask AI** takes a plain-English instruction such as *"Make this Jenny, quieter and more resigned"*: click **Preview** to see the proposed change, then **Apply & re-synth** to keep it.

### Getting a second opinion from the Director on one beat

- **Re-run director** asks the Director to look at the current beat again. You can give it a *Hint*, such as "Sylvester is answering Jenny here".
- **Audit story** (also **Audit director** on Pipeline) runs the Director over every dialogue beat in the background. It is resumable; tick *redo audit* to start over. Afterwards, set the Proof filter to *Director: speaker differs* or *Director: any difference* to step through only the disputed beats. Those beats are flagged **⇄ spk** in the list.

When the Director disagrees, the Director panel shows:

- what it objects to, e.g. *"Speaker: you have Jenny; the director thinks Sylvester is speaking (60%)"*, plus any mood or delivery changes;
- the Director's reason, quoted from its answer;
- a table of your values next to its values, with a **Take director's?** checkbox for each field that differs.

Then choose one of:

- **Use ticked** saves only the ticked fields. Any unticked field keeps your value.
- **Use ticked & re-synth** does the same, then re-synthesizes the beat.
- **Keep mine** keeps your values and records that you overrode the Director. The beat no longer counts as disputed.

Speaker changes are unticked by default, because the Director's speaker calls are its least reliable suggestions. **Your values always win:** if you start synthesis or Build Audio while suggestions are still open, the studio warns you and uses your current values.

## 6. Create and edit voices

Open **Voices**. Each cast slot goes through four stages, and a chip on the slot shows its progress.

1. **Casting spec**: click **Compile casting spec**. The casting LLM reads the character's lines and how the narration describes them, then writes:
   - age and gender, pitch and timbre, accent and diction, pace and cadence;
   - a *VoiceDesign prompt*;
   - a *Sample line* to audition with.

   Edit any of it and click **Save spec**. *Evidence the casting model saw* shows the lines it based the spec on. **Recompile with LLM** replaces your edits.
2. **Takes**: click **Render 3 takes**. VoiceDesign speaks the sample line in the designed voice, using three different random seeds. Play each take with ▶, then click **Render 3 more takes** if none fit. Aim for takes of about 10–15 seconds.
3. **Voice & mood clips**: click **Use as voice** on the best take. It becomes the slot's `neutral.wav` reference clip. Under *Mood clips* you can optionally add a clip per mood, such as `angry.wav` or `sad.wav`; moods without a clip fall back to the neutral clip.
4. **Preview & synthesis**: choose a *Preview mood*, type a *Preview line*, and click **Preview** to hear IndexTTS clone the voice. *Advanced IndexTTS controls* adjust speaking rate, emotion strength and the emotion baseline. Click **Save voice**, then **Re-synth N beats** to update that character's existing lines.

To cast everything at once, use **Compile all specs** and **Render takes for all slots** at the top of the page, then choose a take on each slot. A locked slot (🔒) is skipped by bulk runs. **Export voices** and **Import voices** move a finished cast to another project or machine.

## 7. Preview the segments

- **One beat**: on **Proof**, use **Play**, **Replay**, **Prev** and **Next**, or the keyboard: Space plays or pauses, ← and → step between beats, and O marks the beat OK. After changing a beat, click **Re-synth** to regenerate its audio.
- **Everything not yet synthesized**: click **Synthesize** on **Pipeline**. Beats that already have audio are skipped.
- **Everything, from scratch**: click **Re-synth everything** on **Pipeline** (for example after changing voices or reference clips). It runs in the background and takes you to the Pipeline progress bar; you can keep proofing or switch tabs, and **Cancel** stops it.
- **Listening straight through**: on **Finishing**, the **Dry Run** player plays beat audio in story order and shows the full text and speaker of the beat being played under its buttons.
  - When something sounds wrong, click **Pause**, then **Open in Proof**, and fix and re-synth that beat.
  - Back on Finishing, **Resume from here** continues from where you stopped.
- **Script read-through**: **Generate Script** on Finishing produces an acting script, with spoken lines and stage directions from mood and delivery. It's a quick way to review attribution before any audio exists, and **Download** saves a copy.

## 8. Sign off and build the audiobook

1. **Sign off each beat.** When a beat is right, click **Mark OK** (or press O) on **Proof**. *Inspection* on Finishing counts how many beats are signed off. Choose *Unproofed only* in the beat filter to find the remaining ones.
2. **Finish proofing.** Once every speakable beat is Mark OK, the **Finish proofing** button in the header unlocks. Click it to record that proofing is complete for the project.
3. **Build Audio.** On **Finishing**, **Build Audio** re-synthesizes every speakable beat with the final voices and settings, as a background task shown on the Pipeline progress bar. It stays disabled until every beat is Mark OK.
4. **Build Audiobook.** **Build Audiobook** assembles the beat audio in order and normalizes loudness to audiobook levels (-23 LUFS) in two passes. The result is a single MP3; click **Download MP3** when it's done. Tick *Keep chapter WAVs* if you also want the per-chapter files.

From the CLI, the equivalent steps are:

```bash
uv run smartnarrator synth <job_id> --force       # rebuild every beat
uv run smartnarrator master <job_id>              # chapter masters (add --m4b for M4B)
```

**Export project** on Finishing saves the whole project as a zip, which **Import project** restores on another machine.

## Troubleshooting

- **A task looks stuck.** Open **Pipeline** to see the live log, or click **Pipeline log** in the progress bar. **Cancel** stops the task, and every step can be resumed.
- **Takes or synthesis fail on a remote server.** Make sure the IndexTTS (:9880) and VoiceDesign (:9881) servers are running. See [PREREQUISITES.md](PREREQUISITES.md#running-the-tts-engines-on-another-machine).
- **The speech server keeps restarting during synthesis.** A long beat can make it run out of memory, and macOS then kills it; synthesis waits for the restart and retries, but the same beat will crash it again. Run `smartnarrator split-long-beats <job_id>`, or split the beat by hand on **Proof**. Lowering `tts.max_chunk_chars` in `config.yaml` also shortens each request.
- **The Director gives no answer for a beat.** Beats without quoted speech are skipped on purpose. For other beats, use **Re-run director**, or rerun the audit (finished beats are reused).
