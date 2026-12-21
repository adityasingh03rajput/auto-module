# Prompt: Port the complete Nus Companion source into Screen Share

## Goal

Extract the complete source implementation of Nus Companion from its installed
application and port it into the Screen Share project. Preserve every
dependency and every piece of local execution logic. Do not add Chrome browser
specific constraints. Keep the existing Screen Share functions and element IDs.
Use only two LLM pathways: Groq (free) and paid providers (OpenAI/Anthropic/
Gemini/NVIDIA) via the ported createLLM. Keep telemetry for task initiation,
iteration counts, and completion states.

## Source

- Installed app: `C:/Users/Victus/AppData/Local/Programs/nus-companion`
- Extracted source: `C:/Users/Victus/AppData/Local/Temp/nus_extract`
- Main entry: `C:/Users/Victus/AppData/Local/Temp/nus_extract/companion/index.js`
- Source tree: `C:/Users/Victus/AppData/Local/Temp/nus_extract/companion/src`
- Hands: `src/hands/` (agent.js, actions.js, prompt.js, reply.js, consent.js)
- Guide/UIA: `src/guide/` (session.js, settle.js, sensitive.js, pointing.js, etc.)
- Reflex sidecar: `src/reflex/` (index.js, executor.js, router.js, hands.ps1)
- Probe sidecar: `src/lag/` (index.js, page-probe.js)
- LLM: `src/llm.js`
- Context: `src/context-pack.js`, `src/nus-context.js`, `src/profile-context.js`

## Target

- Project root: `D:/screen share`
- Python client: `sca_client/` (desktop.py, cloud.py, web.py, llm.py, telemetry.py)
- Controller: `index.html`
- Bridge: `bridge/bridge.py` (parity with sca_client)
- Assets: `llm/llm.js` (verbatim Nus copy)

## Trace: "Open Whatsapp text Pranav Hi"

1. Intent arrives as a user string: "Open Whatsapp text Pranav Hi".
2. HandsAgent.run(request) sets state to running and calls loop().
3. Each loop iteration:
   a. read() captures the foreground window and UIA element list with physical rects.
   b. app tracking: the foreground app is recorded as the task's app set.
   c. The LLM (createLLM) is called with SYSTEM + userTurn(goal, request, window, elements, history, note, memory).
   d. The model streams a reply with action tags, e.g. [DO:open_app name="WhatsApp"].
   e. Actions run in order through createActions().run(name, args, ctx).
4. open_app("WhatsApp"):
   - Looks up the app in the app list.
   - Activates the window if already running, else launches it.
   - Waits for the window to come to the front (awaitFront).
   - Sets ctx.target = { name: "WhatsApp" } so later keys only go to WhatsApp.
   - Returns "WhatsApp is in front".
5. Next iteration: read screen shows WhatsApp UI.
   - The model plans the next actions, e.g. click the search box, type "Pranav", click the chat, type "Hi", press Enter.
   - type action: resolves the field, checks it is not a password field, clicks it, types the text, presses Enter if submit=true.
   - wrongWindow check ensures keys never go to another app.
   - sensitiveTarget blocks password fields.
6. When the model emits done and the last action succeeded, finish('ok', ...) is called.
7. State returns to idle. Telemetry logs task_init, iterations, and completion.

## Porting instructions

1. Copy the complete source tree:
   - Copy `companion/src/**` into `D:/screen share/nus_port/src/**`.
   - Copy `companion/home/**` and `companion/renderer/**` if UI is needed.
   - Keep `llm/llm.js` as the verbatim Nus LLM module.
2. Port JavaScript modules to Python where the client is Python:
   - `src/hands/actions.js` -> `sca_client/actions.py` (open_app, type, press, scroll, drag, open_url, web_search, find_files, open_file, wait, look).
   - `src/hands/agent.js` -> `sca_client/agent.py` (HandsAgent loop, state machine, settle, consent).
   - `src/hands/prompt.js` -> `sca_client/prompt.py` (SYSTEM and userTurn).
   - `src/hands/reply.js` -> `sca_client/reply.py` (AgentStream tag parsing).
   - `src/guide/sensitive.js` -> `sca_client/sensitive.py`.
   - `src/guide/settle.js` -> `sca_client/settle.py`.
   - `src/guide/chooser.js` -> `sca_client/chooser.py`.
   - `src/reflex/hands.ps1` -> keep as sidecar script in `sca_client/reflex/hands.ps1`.
   - `src/reflex/executor.js` -> `sca_client/reflex_executor.py`.
   - `src/lag/page-probe.js` -> `sca_client/page_probe.py`.
   - `src/context-pack.js`, `src/nus-context.js`, `src/profile-context.js` -> `sca_client/context.py`.
3. Preserve local execution logic:
   - UIA probe sidecar: PowerShell script reading foreground window and element tree; endpoints /uia, /uia/focused, /uia/frompoint.
   - Hands sidecar: PowerShell script for mouse/keyboard/window activation; endpoints /mouse/click, /keys/text, /keys/press, /mouse/scroll, /mouse/drag, /win/activate.
   - File search: PowerShell over home folders with environment variables, never joined into the script.
   - Browser launch: registry App Paths, spawn detached, no cmd.
   - Default browser detection: registry UserChoice.
   - Window activation: by name, with minimized restore.
   - Sensitive field guard: refuse password fields before any input.
   - Target window tracking: ctx.target, wrongWindow check, re-activation before type/key.
   - Telemetry: task_init, iteration, completion to telemetry.log.
4. Endpoints to expose on the bridge (authed with bridge token):
   - /uia, /uia/focused, /uia/frompoint
   - /mouse/click, /keys/text, /keys/press, /mouse/scroll, /mouse/drag
   - /win/activate
   - /files/search
   - /browser/launch
   - /open/path, /open/app, /open/url
   - /llm (paid provider lane)
   - /screenshot
5. Dependencies:
   - Python: pywebview, (no new npm deps since porting to Python)
   - System: PowerShell 5+, Windows 10/11 for UIA
   - Keys: GROQ_API_KEY for fast lane; OPENAI_API_KEY/ANTHROPIC_API_KEY/GEMINI_API_KEY/NVIDIA_API_KEY for paid lane
6. Constraints:
   - No Chrome browser specific constraints.
   - Keep existing Screen Share element IDs and functions.
   - Two LLM pathways only: Groq and paid providers.
   - Perchance generateText remains the default controller path; /llm is opt-in.
   - Do not rebuild the zip unless ordered.

## Acceptance criteria

- A task like "open notepad and type hello" executes locally and types into Notepad.
- A task like "open whatsapp text Pranav Hi" opens WhatsApp, finds Pranav, types Hi and sends.
- Password fields are never typed into.
- Keys never go to a window that is not the task's target.
- Telemetry.log shows task_init, iteration, and completion for every task.
- All Python files pass `py -m py_compile`.
- The client starts with `py -m sca_client` and logs in with the saved license.