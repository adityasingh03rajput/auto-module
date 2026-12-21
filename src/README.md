# Undo note (0aq): the 0ap minimal-screen rebuild was undone at the user's request.
# Host page restored to the previous full version (last saved base + one-code pairing,
# client panel, and full-powers client updates re-applied and re-verified live).
# PC client restored to v1.3.4 (the v1.3.5 startup-prompt edit was reverted).

# Screen Share AI Agent

Chat with Chloe, your warm companion assistant — by text or live voice call,
**no screen needed**. Screen sharing is an optional tool: when the user shares
a screen (or attaches an image), Chloe can look along, read text, spot errors,
and guide step-by-step. Built on Perchance's `generateText` vision (image
Blob in the instruction array) for screen asks; plain text-only instructions
for ordinary chat.

## How it works
- **Chat first (main job)** — with nothing attached, every ask (typed, quick
  chip, or live voice call) runs as a normal companion conversation:
  `buildInstruction` switches to CHAT RULES (full Chloe style — first person,
  *actions*, dialogue in quotes; focused mode still answers directly first but
  at natural length; no screen references, no "not visible", never asks the
  user to share). Previously asks without a screenshot were refused outright;
  now only Watch mode (which needs something to watch) requires a screen.
  "**Chat only — put screen away**" button detaches the current frame
  (`detachScreen()`) and returns to pure chat. Quick chips include
  "Just chat with Chloe" / "How are you, Chloe?" alongside the screen chips.
  Verified: no-screen "how are you" → warm in-character reply asking back;
  "capital of France?" → "Paris!" briefly; sample screen → focused 404 answer
  still works; detach → normal chat resumes.
- **Share screen** — `navigator.mediaDevices.getDisplayMedia()` (screen / window / tab).
  Track `ended` event auto-cleans up when the user hits the browser's Stop sharing.
- **Capture frame** — draws the `<video>` to a canvas (max 1280px wide), JPEG blob.
  While sharing, `frameMode="fresh"` (default): **every** ask (chat, quick
  actions, live call, Watch mode) captures a brand-new frame at ask time via
  `captureFreshFrame()` — never reuses a stale still — while keeping the live
  video visible on stage. Clicking a thumbnail (or uploading/pasting) switches
  to `frameMode="attached"` (that still is reused until Capture frame returns
  to fresh mode and restores the live video). Frame strip capped at 24.
- **Fallbacks** (mobile, blocked `getDisplayMedia`, privacy): upload image,
  paste image (Ctrl+V), drag & drop onto the stage, or **Try sample screen**
  (a synthetic canvas mock dashboard with a 404 error, great for demos/tests).
- **Ask** — `root.generateText({instruction:[staticPersona+transcript, task, blob, suffix], onChunk})`.
  Image is placed late in the instruction so the static text prefix stays
  prefix-cache friendly while the screenshot changes every call.
- **Agent modes** (persona system prompts): **Chloe** (default; her definition + code taken
  from perchance.org/ai-character-chat's starter character — warm companion assistant,
  medium-length green hair, mage/librarian attire, first-person, *actions in asterisks*,
  speech in quotes; adapted so she sits beside the user and glances at the attached
  screenshot), Guide, Debugger, Tutor, Narrator, QA Tester —
  each scoped to only its job (e.g. Guide gives numbered steps with no preamble/recap;
  Debugger only quotes the error + fix). Switching persona clears the transcript so the
  cached prefix matches the new persona. A **Focused answers** toggle (on by default) adds
  strict rules on top of every persona: answer only what was asked, answer-first, no screen
  summary/preamble/tips unless requested, under ~60 words unless steps/listing/detail were
  asked, "Not visible in this frame." for missing facts (but how/what-to-do questions are
  answered from visible elements). For Chloe, focused mode keeps her voice with a light
  touch of character (brief *action* + warm dialogue, under ~90 words, direct for simple
  questions — per her own "don't roleplay when it's not called for" rule). Watch mode likewise
  replies exactly "Nothing new." when nothing changed. No filler speech in live mode.
  Chat rendering styles `*actions*` as teal italics; **speech is dialogue-only**
  for Chloe (`cleanForSpeech` state machine): only text inside quotes is
  voiced — asterisk actions (including ones spanning streaming chunks),
  unasterisked third-person narration ("She leans in…", verb-initial
  "Tilts her head…", gerund tails "looking delighted…") and thoughts stay
  silent. Plain unquoted answers still speak, and other personas (Guide etc.)
  speak their full cleaned text. Chloe's instructions tell the model to keep
  all narration in *asterisks* and everything she says in quotes. Her avatar
  (from ai-character-chat, on the permanent uploads.dev host) shows in the
  call orb when Chloe is selected.
- **Watch mode** — interval (10–60s slider) re-captures (when streaming) and
  auto-analyzes; skips ticks while a reply is in flight.
- **Agent voice (Paradee)** — primary TTS is the Paradee v1.3 local neural
  voice (module at user.uploads.dev, 8 Kokoro voices, ~20 MB one-time bundle,
  then offline; `tts.say(text,{voice,signal})` → MP3 blob played via `Audio`,
  speed via `playbackRate`). Lazily loaded on first voice use / live start with
  progress in the status line. Engine select: Auto (Paradee → browser voice
  fallback), Paradee, or Browser (`speechSynthesis`). This fixes devices with
  no browser voices (Firefox/iOS) where the old speechSynthesis-only voice was silent.
- **Sample voice (clone-style match)** — engine option that pitch-matches the
  Paradee voice toward the uploaded sample (hosted permanently at
  user.uploads.dev, local `src/universfield-child-voice-no-243751.mp3` as
  fallback; 2.9s child voice "No, no, no, no!", ~333 Hz median F0). True neural
  cloning needs a much longer sample (min ~10s, best 30–60s of one clean voice)
  and cloning models are ~1–2 GB, so in-browser the app analyses sample pitch
  (autocorrelation) and raises the Paradee voice with SoundTouch — **capped at
  ×1.30** (total incl. emotion ×1.38): whisper-retranscription tests showed
  ×1.30 words stay clear while ×1.45+ garbles into fumbling. Natural duration
  is restored by measuring shifted vs original length and correcting
  `playbackRate` (pitch-preserved), effective rate clamped ≤1.2× so a high
  Speed slider can't rush it; shifted audio is peak-normalized to 0.92 for
  consistent loudness, and a blocked `play()` is retried after unlocking audio
  (previously it silently fell back to a possibly voiceless browser engine).
  **Emotional delivery (27 emotions)**: an Emotion picker (Auto + Positive/Warm:
  happy, excited, cheerful, warm, conversational, calm, empathetic, reassuring,
  proud, playful; Neutral/Functional: neutral, informative, serious,
  authoritative, dramatic, whispered, curious, surprised; Negative/Intense:
  sad, angry, frustrated, anxious, nervous, fearful, sarcastic, disappointed,
  exhausted) persisted in settings. Auto classifies each sentence by keywords/
  punctuation; a picked emotion forces that delivery on every reply. Each
  emotion is a preset of pitch multiplier (0.88–1.19; clone total capped
  ×1.42 — Whisper tests: pitch 0.85–1.20 all intelligible), pace multiplier
  (0.82–1.16, pitch-preserved playbackRate), gain and loudness target (e.g.
  whispered gain 0.55/norm 0.50, angry norm 0.98, exhausted slow+quiet), applied
  via SoundTouch in Paradee/clone engines and utterance pitch/rate/volume on
  the browser voice. The default warm/conversational presets still shift
  (×1.04–1.05) so ordinary sentences no longer sound flat.
  **Voice-acting direction layer** (from the attached performance guidebook +
  director spec): delivery is directed as close 1-on-1 conversation, never
  announcer-like. Auto mode first picks a conversational state — greeting
  ("warm, relaxed, lightly upbeat"), acknowledging ("calm, grounded,
  attentive"), explaining ("clear, steady, matter-of-fact"), apologizing
  ("empathetic, unhurried, softly reassuring"), confirming ("reassuring,
  concise, gently confident") — then tints it with the felt emotion at 60%
  strength (micro-emotion, not theatrical); a picked emotion in the dropdown
  still applies at full strength. Spoken text is prepared for the voice only
  (visible chat text unchanged): markdown stripped, links/emails replaced,
  abbreviations expanded, and numbers made speakable — currency, percents,
  times ("three thirty pm"), decimals, years ("twenty twenty-four"), error
  codes digit-by-digit ("four oh four"), long codes with pauses. Slow states
  get breath commas in long comma-free sentences. Long sentences are spoken
  as thought chunks (split at commas, ≤4): brisk through transitions, slowed
  on key words/numbers/names (only 1–2 stressed per sentence), pitch rising
  slightly at the start, landing down at the end for certainty (rising for
  questions). Chloe's own dialogue instructions ask for short spoken thoughts
  (1–2 sentences) in first/second person. Whisper-verified: prepared line
  with 404 / 3:30 PM / #12345 / $24.50 / 12.5% / 2024 retranscribes correctly.
  **Google Gemini TTS guide finetune** (checked aistudio.google.com/learn/
  text-to-speech + speech-generation prompting guide): pick one stable
  character voice upfront (voice labels now carry Google-style descriptors —
  Heart Warm, Puck Upbeat, Fable Gentle narrator…); plain delivery first —
  everyday Auto states tint emotion at only 35% (strong feelings 60%);
  inline vocal tags (`<pause>`, `<soft laugh>`…) in dialogue are played as
  pauses, never read aloud (math `<` comparisons preserved); CAPS key words
  slow their thought segment for stress; casual chat may include occasional
  natural hesitations, factual/screen answers never do. Note: Google's own
  TTS needs an API key, which cannot safely ship in a public page, so the
  guide's directing method is applied to the in-browser Paradee/Kokoro voice
  instead of calling Gemini TTS.
  **Accent & intonation routing (§7/§8, code layer):** Paradee/Kokoro's
  `say(text,{voice})` has no accent/style parameter, so accent is voice
  selection + cadence — `ACCENT_STYLE`/`accentForCurrentVoice()` map each
  voice id to a rhythm descriptor appended to the directed style in
  `directedEmotion()` (heart/puck "crisp, neutral American English";
  isabella/fable "warm, understated British cadence", rate ×0.97–0.98;
  alpha/omega "soft, rhythmic Indian English, unhurried", rate ×0.95 with
  `cadenceEven` damping per-segment rate swings for even syllable timing)
  plus small pitch/pace factors; browser engine derives the same map from
  the picked voice's `lang` (en-GB/en-IN/fr/es). Words are never phonetically
  respelled, slang-loaded, or consonant-dropped (`prepareSpokenText` passes
  names/terms through; Chloe's instructions say the same). Pitch ascent/
  landing is routed per thought segment in `speakOne()`: a segment ending
  in `?` rises (×1.05 single-thought / ×1.06 final segment — genuine
  questions only), statements land down (×0.985 / ×0.96), mid-sentence
  segments held across a comma keep a ×1.015 continuity lift, first
  segments ×1.02; single-thought sentences no longer get the opening lift.
  Browser fallback applies the same rise/landing to the whole utterance.
  Diagnostics: `lastAudioDiag` now records `accent`, `intonation`, `style`.
  Verified (scratch/verify14.js): per-voice accent/style/rate correct in
  Auto and forced-emotion modes; single statement → statement-landing,
  single `?` → question-rise, 4-thought statement ends landing, 2-thought
  question ends rising — all played=true within the clone ×1.42 cap. "Play sample"
  plays the reference file; a hint in the voice box states the 30–60s sample
  length a true clone needs.
  Note: the sample ships in `src/` with the generator, publicly.
- **Streaming speech** — a sentence streamer feeds `generateText` chunks into
  the speech queue sentence-by-sentence, so the agent starts talking while the
  rest is still generating. Live mode also speaks a filler ("Let me look at
  your screen.") immediately. Speech queue is token-guarded; interrupt aborts
  synthesis (`AbortController` passed to Paradee), pauses audio, cancels
  browser TTS, and drops queued sentences. Settings persist (`screenAgentVoice2`).
- **Live voice call (orb, to-and-fro)** — phone-call UX: Start voice call
  button, call timer, animated EQ bars, Mute mic / End call. Continuous
  listening with endpointing: speech recognition stays ON during
  listening/thinking/speaking (auto-restarted on session end), interim
  transcript shown live, and a 950ms pause auto-sends the question — no
  tapping to send. After each spoken reply it automatically listens again.
  Barge-in: talking over the agent (endpoint-detected) or tapping the orb
  stops speech+generation and takes the new question; questions asked while
  busy queue as `pendingLiveQuestion` and dispatch when the old turn unwinds.
  **Self-echo protection** (the mic hears the agent through the speakers):
  while speaking, recognition results pass a strict echo filter
  (`isEchoText` — last 12 spoken sentences; word overlap ≥0.45, any matching
  3-word run, or ≤2-word fragments all count as echo), endpoint barrages are
  ignored in the first 1.2s of each sentence and need ≥3 words; thinking
  state is unfiltered (agent silent, so heard speech is the user). Fake-SR
  verified: echoing her own spoken dialogue back does not interrupt, a real
  unrelated barge-in still does.
  No-SR browsers: MediaRecorder segments cut by VAD silence (1.1s),
  transcribed with on-device Whisper; silent segments auto-restart.
  Half-duplex while speaking (loudness never barges — her own voice is loud
  in the mic; tap the orb to interrupt).
- **Agentic work on calls** — on a live call Chloe can *do* things, not just chat:
  (1) Spoken commands execute locally with no AI round-trip (`handleCallCommand`
  in `doAskLive`): end/hang up call, mute/unmute mic, capture frame, share/stop
  sharing, detach screen, load sample screen, download frame, export chat,
  watch/stop watching screen (goal extracted: "watch for errors"), set emotion
  ("sound sad"), switch Paradee voice, switch persona, speak slower/faster.
  Recognized commands bypass the speaking echo guard (`isCallCommandText`) so
  short commands work even while she talks. Confirmations resume listening via
  `speak(text,onDone)`.
  (2) Proactive call watch (`startCallWatch`/`callWatchTick`): every watch-slider
  interval (min 8s) captures a fresh frame, signatures it (32×18 luminance
  grid), and only when the screen actually changed runs a Watch ask with the
  user's goal — silent ("Nothing new." never spoken: watch asks don't stream
  speech; a real finding is spoken via `speak()` after the check). Stopped by
  `stopCallWatch` on end-call/command.
  (3) Model action tokens: replies may end with hidden
  `[[action:name:arg]]` tokens (injected by `buildInstruction` in chat and on
  calls, suppressed during the verify pass), parsed by `extractActionTokens`
  (arg = rest of token, may contain spaces; `fill` splits on `|`), stripped
  from chat/speech/streaming display, and executed in order (up to 4) by
  `executeAgentActions` → `executeAgentAction`, with results in
  `lastActionResults`.
  (4) In-page task execution (user: "it should be able to perform user tasks,
  like clicking"): `findClickable`/`findField` locate this page's real
  elements by visible text/id/aria-label/label/placeholder (generic words
  like box/button/dropdown ignored when scoring), `highlightEl` rings and
  scrolls to the target, then a real `.click()` / native value-set +
  `input`/`change` events / synthetic `KeyboardEvent`s (`pressKeyByName`) /
  `scrollByAction` make the page's own handlers fire. Actions: `click`,
  `fill`/`type` (works on selects too — picks the option), `press`,
  `scroll_page`, `focus`, plus the earlier capture/describe/watch/sample/
  download/detach/set-emotion/end-call. Spoken (`handleCallCommand`) and
  typed (`submitAsk`) commands — "click Test voice", "type hi into the ask
  box", "fill the emotion dropdown with sad", "press Enter", "scroll to the
  bottom" — run locally via `handleTaskCommand` with no AI round-trip, and
  bypass the speaking echo guard (`isCallCommandText`). After mutating
  actions, `askAgent` runs one verify follow-up ask (tokens disabled via
  `opts.verify` → `buildInstruction(...,allowActions=false)`) so Chloe
  confirms from the result instead of claiming success blind. Honest
  boundary, stated in the instructions and UI hint: a browser page cannot
  click the user's real desktop/other apps (shared screen is view-only);
  for those Chloe must tell the user exactly where to click. Fake-SR +
  live-model verified (scratch/verify13.js, verify15.js): typed fill sets
  the ask box, token fill selects `sad` in the emotion dropdown, 3-step
  focus→fill→scroll runs in order, "click Test voice" clicks the real
  button locally and (in chat) via a model-emitted token, followed by the
  verify reply; unknown targets fail with a clear message, never silently.
  Fake-SR verified end-to-end (scratch/verify13.js): watch-for-errors
  on the sample screen → Chloe spots the 404 unprompted and speaks it; "sound
  sad" mid-speech applies sad; capture/stop/end commands all resume/end cleanly.
- **Model bridge (editor-model powered frontend)** — user clarification:
  "power" means the AI model in this editor session powers the frontend
  (not literal PC control, which remains the optional Desktop bridge
  below). The page's **Model Bridge** panel (under Desktop bridge) queues
  requests — text plus optionally the current screen blob — in
  `screenAgentModelBridge` localStorage (blobs in-memory only). The user
  says "check the bridge" in the editor chat; the model then reads
  `__screenAgent.modelBridgeItems()`, views the screen via
  `modelBridgeView(id)`/snapshot, acts with `executeAgentActions`
  (click/fill/press/scroll/bridge_*), and replies with
  `modelBridgeReply(id,text,actions)` — actions run first, then an
  "Agent · Model bridge" bubble is posted (spoken if voice on) and the
  item is marked done with results. Verified live end-to-end
  (queued via the UI → model read the sample screen's Error 404 →
  clicked Test voice → reply bubble + `[done]` in the list, visible in
  snapshots). This needs no bridge.py running; it works whenever this
  editor session is the one driving the preview.
- **Desktop bridge (export companion)** — `bridge/bridge.py` (in the exported
  zip, not shipped in the generator): a stdlib-only Python server on
  127.0.0.1:8765 with a random Bearer token, CORS limited to perchance.org/
  localhost. The page's new **Desktop bridge** box (under Agent voice;
  `screenAgentBridge2` localStorage, auto-reconnects when a token is saved)
  connects via `bridgeCall`/`bridgeTest`, and new actions in
  `executeAgentAction` — `bridge_screenshot` (attaches the PNG via
  `setCurrentImage`, so Chloe sees the whole desktop), `bridge_click`/
  `bridge_move` (relative 0–1000 or absolute px), `bridge_type`,
  `bridge_key`, `bridge_scroll`, `bridge_status` — power real desktop
  control *from this page*. Spoken/typed shortcuts in `handleTaskCommand`:
  "connect desktop bridge", "take a desktop screenshot", "click at 500 300".
  Windows automation via PowerShell/.NET (screenshot/mouse/SendKeys),
  macOS via osascript (+optional cliclick), Linux via xdotool. Export zip
  (`scratch/export/screen-share-ai-agent.zip`, attached in chat) contains
  generator/ (main.pjs, index.html, src/) + bridge/ + EXPORT-README.md with
  run/security instructions. Verified: bridge.py syntax-checked via Pyodide
  (ast.parse+compile); page side tested against a mock bridge
  (scratch/verify16.js) — connect/screenshot-attach/click/move/type/key/
  scroll all ok with correct auth+bodies, bad coords and missing token fail
  cleanly with instructions. (The mock stands in for the real bridge because
  this preview browser has no local bridge running; run bridge.py locally
  for the real thing.) **MQTT relay transport (v1.2.0, from the user's
  attached `pc_bridge.py` pattern):** Chrome Local Network Access blocks
  https→loopback fetches even with PNA headers (verified: every request
  type Failed-to-fetch from the editor iframe), so `bridge.py --mqtt`
  also connects outbound via TLS to a public broker (EMQX default) while
  the page connects outbound via WSS (`bridgeViaMqtt`, lazy `mqtt@5.10.4`
  from esm.sh; CODE field in the bridge panel, persisted in
  `screenAgentBridge2`). Topics `screenagent/v1/<CODE>/up|down`, JSON
  hello/call/result + `shot` chunks (30 KB seq) reassembled page-side;
  same `dispatch_call` as HTTP. PUBLIC-relay warning in UI/README: broker
  sees plaintext — fresh code/token per run, stop when done. Verified
  end-to-end against the real broker.emqx.io with a simulated PC
  (scratch/verify17.js): hello→ready, chunked screenshot attached,
  click/type/key dispatched with token, bad token rejected cleanly.
  Bridge.py syntax-checked via Pyodide after each revision.
- **Cloud Host Agent (cloud-generated init key → local agent)** — the
  generator's `<script type="text/x-server-plugin">` is the cloud side: it
  generates a 64-hex-char initialization key into durable server `state`
  (byte0=1, byte1=len, bytes2..=key; never in public source), reveals it
  only via `cloudInitKey`/`cloudRotateKey` RPCs to a proven dev
  (`socket.proveDev()` + `conn.isDev`), authenticates page connections via
  `cloudAuth` (in-memory authorized set), and runs ticket-paid backend
  jobs via `cloudGenerate` → `jobs.generateText` (authorized only, ≤4
  in-flight per `conn.net[3]`, prompt ≤24000 chars) with results published
  on pubsub `cloud:<id>` from `onjobresult` (deduped, 12-min tick expiry).
  **Baked-key exe variant:** `CLOUD_BAKED_HASH` in the server source is
  sha256hex of a 256-bit key baked (XOR-obfuscated) into the standalone
  `ScreenAgentBridge.exe` (.NET Framework console PE built via the
  Browser Devkit managed Roslyn compiler against net48 reference
  assemblies; embeds bridge.py, extracts it + `cloud-key.txt` to
  `%TEMP%\ScreenAgentBridge\`, spawns `py -3/python bridge.py --cloud
  --mqtt`). Before any state key exists, `cloudAuth` accepts the baked
  key by hash and `cloudInitKey` returns `{baked:true}` (plaintext only
  in the exe/console/cloud-key.txt); dev Rotate switches to a state key
  and disables baked auth. Anyone holding the exe can extract the key —
  personal use only. Verified: PE entry token 0x06000007, `BakedInfo`
  invoked in the managed runtime, wrong key rejected + baked key
  connect + ticket ask exact in the emulator, payload build source
  scrubbed after link.
  The page panel (under Model Bridge; key only in
  `screenAgentCloudKey1` localStorage) connects socket + a separate MQTT
  client to topics derived from the key:
  `sca/v1/<sha256("screenagent-cloud-v1:"+key)[0:32]>/task|reply`. Every
  cloud↔local message is HMAC-SHA256 signed over `t|id|ts|nonce|data`
  (±600 s window + nonce replay cache): `llm-prompt` (ticket or direct
  streaming mode → signed `llm-chunk`/`llm-result`), `exec` (signed
  desktop task; screenshot results return as signed `exec-shot` chunks +
  `exec-result`). `bridge.py --cloud` (v1.3.0) is the local side: key from
  `--cloud-key` / `SCREENAGENT_CLOUD_KEY` / `cloud-key.txt` beside
  bridge.py (never printed), subscribes `/reply`, publishes `/task`,
  executes signed execs via the shared `dispatch_call`, and exposes
  `POST /cloud/ask` + `GET /cloud/status` (bridge Bearer token) so other
  local agents on this PC can route prompts to the Perchance backend and
  await replies. Full-powers client (0an, bridge v1.3.4): paired by code,
  the client page (`/send`, "Chloe — your PC client") gets chat log, Talk
  (browser SR) + speak-replies (browser TTS), Share screen (getDisplayMedia
  → chunked frames via `POST /frame` → host attaches + answers in mode
  "agent" through the full `askAgent` pipeline with bridge_* desktop
  actions, send_ui and verify iterations; page-DOM tokens are filtered out
  in client sessions), and SDUI: host publishes signed `ui` messages
  (confirm/choices/form/text/status, via panel buttons or the
  `[[action:send_ui:...]]` agent token), client renders them and posts
  answers to `POST /ui-result`, which the host shows and (ask=true) feeds
  back into `askAgent`. One-code pairing (0ak): the host page's Create/Join code
  also derives the cloud pairing key
  (`sha256("screenagent-session-cloud-v1:"+CODE)`, JS≡Python verified) and
  listens on the derived `sca/v1/…` topics — no init-key/socket auth needed
  (llm-prompt answered direct in-page, ticket mode optional with fallback).
  The client pairs by pasting that code into its `/send` page (`POST /pair`)
  or by creating a code right on that page (`POST /create-code`, 0al) and
  joining it on the host,
  or by starting with `--code` alone (code implies cloud+relay; explicit
  init key from `--cloud-key`/env/`cloud-key.txt` still wins when present).
  Bridge v1.3.2. Simplest client surface (0ai): bridge also serves
  `GET/POST /send` — a browser page on this PC where the user types anything
  and presses Send (no token/code typing there); the text lands on the host
  page's prominent "From your PC — client messages" panel (`#clientPageEl`,
  big latest-message display, auto-scrolls/flashes on local-agent arrivals,
  registry `clientReqs`/`uxClientRequest*`), Chloe answers, and the reply
  renders back in the /send browser page. Verified live (scratch/verify18*.js): editor get-key →
  auth → MQTT connect; ticket ask and simulated-local signed prompt both
  returned the exact backend text as signed `llm-result`; direct mode
  streamed chunks; signed exec /status round-tripped; bad-signature
  prompt rejected; Python derive/sign/verify + replay/tamper units pass
  under Pyodide and JS/Python topic derivation matches byte-for-byte.
  Production sockets require the generator saved/on perchance.org
  (external embeds get 4403; unsaved preview uses the emulator).
- **Extras** — quick-action chips, frame history strip (click to re-attach),
  download frame, export chat `.txt`, clear chat, streaming replies with a Stop button.

## Privacy
Captured/uploaded frames are sent to Perchance's AI model for analysis and
shown back to the user; not posted publicly. A visible note under the stage
tells users not to share passwords/banking/private windows. Cloud Host
Agent prompts likewise go to Perchance's text service, and cloud↔local
messages travel signed-but-plaintext over the public MQTT broker (noted
in the panel UI).

## Known limits
- The agent advises only — a sandboxed web page cannot click/type on the OS.
- `getDisplayMedia` needs a user gesture and browser support; fallbacks cover the rest.
- Vision is re-encoded by the plugin (~768px bound), fine print may be missed.

Verified live: sample screen → ask about the 404 → AI quoted the error and URL correctly.
