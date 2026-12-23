# Manual stealth testing: walkthrough

This walkthrough uses a real keyboard, mouse, screen and browser to measure what a page can observe when Que runs.

| Document | Use it for |
|---|---|
| **This file** | How to run a manual session end to end: setup, calibration, every test, analysis and recording. |
| [STEALTH_AUDIT.md](STEALTH_AUDIT.md) | The audit harness itself: modes, exit codes, evidence model, receipts, statistics. |
| [STEALTH_FIX_LIST.md](STEALTH_FIX_LIST.md) | The single record of findings and their status. Record every result there. |
| [STEALTH_RESEARCH.md](STEALTH_RESEARCH.md) | Background research. |

Tools used here, all in the repository:
- `test/run_stealth.py`: the runner (observer page, isolated Que, native recorder).
- `test/stealth/manual_console.js`: helpers you paste into the observer page's DevTools console.
- `test/stealth/manual.py`: analysis of a run (`analyze`, `timeline`, `calibrate`, `transients`, `windows`).

Manual results are evidence for finding and fixing real issues, not certification. The page offers fixed display presets (for example `single-100`); when your setup differs, pick the closest and describe the real setup in the configuration notes. Official verdicts then stay INCONCLUSIVE, which is expected.

## Quick manual site (no runner)

Use **Test browser grants, revocation and frame permissions** on the overview page to open the permission probes. Exercise the top-level page, same-origin frame and delegated cross-origin frame in both isolation modes. Export the actual permission and API results. Each display request requires a fresh click and source selection. [W3C Screen Capture](https://www.w3.org/TR/screen-capture/)

In **Keyboard**, run the Caps Lock challenge once with Que closed (A, B, C) and once with Que running (A, Caps Lock, B, Caps Lock, C). Caps Lock is Que's key, so it must never reach the page and the two runs must match. The ordinary A, B and C events establish that the page received input during both runs. A difference shows that the page could distinguish those attempts. In **Capture**, a missed frame, source change or stale calibration requires another run before interpreting a quiet interval. The report keeps earlier failures across retries.

Run **Ordinary typing, selection and release order** with Que absent, hidden and visible. In **Focus & pointer**, run **Ordinary drag, pointer capture, and wheel** with Que absent and again with click-through enabled. The browser checks the text, selection, button states and event order. Use **Typing in Que stays invisible to the page** to check that routing returns to the browser after leaving Que's input.

### Physical cases to measure on the workstation

| Runner | Case IDs and configurations |
| --- | --- |
| `test/manual_site/serve.py` | `kbd.caps-challenge`, `kbd.ordinary-edit`, `kbd.typing-passthrough`, `pointer.drag-wheel-order`, `fs.fullscreen`, and `permission.{ordinary,isolated}.{top,same-origin,delegated-cross-origin}.*` in Chrome, Edge and Firefox. Export both the manual report and the permission report. |
| `test/run_stealth.py --mode full` | `key.*`, `input.integrity.stage-1` through `stage-7`, `pointer.locks.*`, `fullscreen.transitions.*`, `boundary.{clipboard,directory,camera,microphone}`, `research.public-origin-network`, and the `stat.*` pairs. Use physical input, each installed keyboard layout and IME, actual camera and audio devices, and the single 100% and dual 100%/150% monitor configurations. The generated guide lists the per-control and per-provider cases. |
| `test/run_capture_audit.py` | `recording.*` monitor, window and tab cases, receiver and local recording, source transitions, audio, and browser picker/native diagnostics. Configure the designated applications and hardware in the capture runner. |

For `permission.*.owned-network`, start `test/stealth/network_origin.py` with `--loopback-origin`, the exact **frame** origin in `--origin`, and a fixed `--port` distinct from the manual site port. Reuse its printed control URL for the reachable and stopped-endpoint trials. Each case retains HTTP and WebSocket outcomes, origin and permission state. For `permission.*.display-audio` and `permission.*.microphone`, use the synthetic quiet and two-tone sequence on the selected audio path. The report records the measured track samples and flags absent or unverified controls.

For a self-judging, click-through version of most of these tests, run `python test/manual_site/serve.py` and open <http://localhost:8765/> in the browser under test. It covers keyboard, focus, pointer, screen capture (calibrated per-pixel diff), audio, timing, clipboard, EyeDropper and manual visual checks, with per-test verdicts and a Markdown/JSON report. It is standalone: no evidence recorder, hash-bound receipts or official verdicts, so record results in STEALTH_FIX_LIST.md as usual.

## 1. Roles and ground rules

- **Operator**: performs physical actions only, in short batches, and reports what they saw that the evidence cannot show (did Que hide, did text appear in Que, did the volume OSD show).
- **Analyst** (a person or an agent): runs the runner and analysis, writes each batch of exact steps, analyses every attempt from the evidence, and records results.
- One batch per area. Analyse immediately. Repeat an attempt only if it was mis-acted or the evidence is ambiguous, and say which.
- Label results honestly: what was **observed** (in the evidence or by the operator) versus **inferred**; mark mis-acted attempts **void**.
- Never kill processes you did not start. Do not edit `src/` during a test session unless that is the session's purpose.

## 2. Before you start

- Windows 11, unlocked, one session. Close any other Que instance.
- The repository's virtual environment with `requirements.txt` installed (commands below use `.venv/Scripts/python.exe`; on PowerShell use `.venv\Scripts\python.exe`).
- The browser under test (the guided runs so far used Edge stable only). The runner opens it with a fresh dedicated profile.
- Know Que's shortcuts, and use the defaults (Settings → Hotkeys → **Reset all**). **Every Que keyboard shortcut starts with Caps Lock**; press Caps Lock first, then the rest. Caps Lock and anything pressed while it is held never reach other apps, and Caps Lock never toggles while Que runs (Que turns it off at launch).

  | Shortcut | Action | Works while hidden |
  |---|---|---|
  | Caps Lock+E | Show/hide Que | yes |
  | Caps Lock+Alt+R | Start/stop recording | yes |
  | Caps Lock+Alt+Shift+Q | Quit Que | yes |
  | Caps Lock+R | Read the newest reply aloud from its start (waits for a pending reply's first word) | yes |
  | Caps Lock+Space | Pause/resume reading aloud | yes |
  | Caps Lock+Z | Restart the sentence being read; again within 2 s goes one further back | yes |
  | Caps Lock+X | Skip to the next sentence being read | yes |
  | Caps Lock+F | Type into Que's input (shows Que and the chat); again while the input has the cursor returns typing to the other window | yes |
  | Right-click on a reply line | Read that reply aloud from the clicked line | no |
  | Caps Lock+Arrow keys | Move Que (hold to repeat) | no |
  | Caps Lock+Alt+W/S/A/D | Move the bottom edge up/down or the right edge left/right (hold to repeat) | no |
  | Caps Lock+W/S | Scroll the chat (hold to repeat) | no |
  | Caps Lock+D | Screenshot | no |
  | Caps Lock+Shift+D | Remove the newest screenshot queued for the next message | no |
  | Caps Lock+Alt+X | Toggle click-through | no |
  | Caps Lock+N | New chat | no |
  | Caps Lock+H | History | no |
  | Caps Lock+A | Dismiss all open protection warnings | no |
  | Caps Lock+` | Stop the reply being generated | no |
  | Caps Lock+1 … Caps Lock+0 | Switch this chat to model preset 1 … 10 | no |
  | Caps Lock+C | Screenshot and answer the interview question (any kind, including follow-ups) | no |
  | Caps Lock+V | Answer the interview question without a new screenshot | no |
  | Caps Lock+G | Suggest a follow-up question or remark for the discussion, without a new screenshot | no |
  | Caps Lock+T | Toggle prompt injection protection | no |
  | Caps Lock+Alt+B | Toggle caching the background across chats | no |

- Avoid browser-bound keys in pass-through tests (for example Ctrl+G opens Edge's find bar, Ctrl+Shift+R reloads the page).
- For audio tests: speakers on, a working microphone, and the Parakeet transcription model downloaded in Que (Settings → Voice) before the attempt.
- Optional for the flashing check: a click-through overlay such as `dimmer.exe` running.

## 3. Start the runner

The runner must keep running for the whole session, so start it in the background and send it commands by appending lines to a command file. From the repository root in Git Bash (any background shell works the same way):

```bash
: > CMDS
tail -f CMDS | .venv/Scripts/python.exe -u test/run_stealth.py --mode full --target source --browser edge --output .stealth-runs/RUN-NAME > OUT.log 2>&1
```

- Use a **new** `--output` directory whenever `src/` or `test/` changed since the last run (resume refuses changed code: `--resume .stealth-runs/RUN-NAME` only for an unchanged tree).
- The offline stage takes 3 to 5 minutes. When `OUT.log` shows `Commands: launch, calibration, ...`, the observer page is open.
- Commands (append a line to `CMDS`, for example `echo launch >> CMDS`):
  - `launch`: start the isolated Que. Que appears at its default position.
  - `calibration`: show the magenta native control window (calibration only).
  - `snapshot`: save display information and a screenshot hash.
  - `quit`: end the session and stop processes the runner owns. Report generation then takes 20 minutes or more (harness bug H-006); there is no need to wait for it.
- After `launch`, confirm the input helper runs the compiled hook engine (the second `--hook-host` process is the venv launcher and never loads it):

  ```powershell
  Get-CimInstance Win32_Process -Filter "name like 'python%'" | Where-Object { $_.CommandLine -match 'RUN-NAME' -and $_.CommandLine -match '--hook-host' } | ForEach-Object { $m = try { (Get-Process -Id $_.ProcessId).Modules | Where-Object ModuleName -eq 'que_hook.dll' } catch { $null }; "{0} que_hook.dll loaded={1}" -f $_.ProcessId, [bool]$m }
  ```

  One process must show `loaded=True`. Otherwise Que is on the slower Python fallback and shows a warning in its chat.

## 4. Prepare the observer page

1. Choose the browser layout:
   - **Key, focus and audio tests:** Edge maximized at normal zoom is enough (no calibration needed).
   - **Capture tests:** the board must lie under Que. Set page zoom to 200 % (Ctrl+plus), click the page, press **F11**, and keep the terminal and DevTools in the bottom ~40 % of the screen. Do not scroll after calibrating.
2. Press **F12**, then **⋮ → Dock side → undock**. Type `allow pasting` if the console asks.
3. Open `test/stealth/manual_console.js`, edit `SETUP_NOTES` (and `CONFIG.window_mode`: `maximized`, `F11` or `normal`) to match the real setup, and paste the whole file into the console. The helpers:
   - `go(id, secs)` starts an attempt (refuses with `NOT CALIBRATED` when a capture attempt has no current calibration); `go(id, secs, false)` for key-only attempts without calibration.
   - `save()` saves the blank evidence review; the page's controls stay locked until you do.
   - `aud(id, micAt, speakAt, secs)` starts an audio attempt that turns on the page's microphone and speaks a phrase at the given seconds.
   - `setroi`, `cal`, `chk` for calibration; `ids("part")` finds long scenario IDs; `st()` reads the status bar.
4. Share the screen: run `$q("capture").click()` and choose **Entire screen**. On the browser's sharing bar press **Hide**, never **Stop sharing**. If sharing stops, the timeline logs `capture-ended` and every later capture result is void until you share again.

## 5. Calibrate (capture tests only)

Calibration proves the page's capture can see a real window at Que's position, so "no pixels changed" means something.

1. With Que visible and `launch`ed, run:

   ```bash
   .venv/Scripts/python.exe test/stealth/manual.py calibrate .stealth-runs/RUN-NAME OUTDIR
   ```

   It prints `FOOTPRINT x,y,w,h` (Que's rectangle plus 24 px) and the screen regions that change. The beacon is the blinking green square on the board; use its region as the beacon ROI (for example `129,132,192,192`). Look at `OUTDIR/screen.png` to confirm the footprint lies on the board. Que itself never appears in it (mss honours capture exclusion).
2. In the console: `setroi("FOOTPRINT", "BEACON")`. Keep the beacon ROI the same size for the whole session.
3. Hide Que with **Caps Lock+E**, then `cal("baseline")`.
4. Send `calibration` to the runner. Drag the magenta window over Que's area, then `cal("positive")`. The timeline's `capture-positive` must report changed pixels.
5. Close the magenta window. Run `setTimeout(()=>cal("negative"),3000)` and immediately move the mouse in circles **outside the footprint and the beacon** (for example at the far right) for about 6 seconds. Edge only delivers frames when the screen changes, and the negative control needs 10 identical frames within 1.5 seconds.
6. `chk()` must return `{calibrated: true, same: true}`. Show Que again with **Caps Lock+E**.

The calibration is silently lost when the page's geometry changes: scrolling, resizing, leaving F11, **Alt+Tab while in F11** (Edge resizes the viewport by 1 px), or a status message changing the page height (pinned by the helpers). Check `chk()` before each capture attempt and recalibrate when it is false. Moving Que also invalidates the footprint; take a new `calibrate` reading and redo steps 2–6.

## 6. Run an attempt

The same routine every time:

1. Run the `go(...)` line from the batch.
2. Within the 5-second countdown, click an empty part of the page **away from Que**. This gives the page focus. A click on Que arms Que's typing mode instead.
3. Act only once the status bar says **MEASURING**.
4. Do not touch DevTools, the terminal or any other window until the status says the interval ended (a stray click there logs a `blur` that looks like a finding).
5. Run `save()`.
6. Tell the analyst what you did and saw, including any deviation from the steps.

## 7. Test catalogue

Scenario IDs are those offered by the page (`ids("part")` lists matches). `input.integrity.stage-1` is a convenient neutral interval for key tests. Expectations describe what the page must see with Que working correctly.

### 7.1 Keyboard

| Test | Steps during MEASURING | Expect on the page | Analyse with |
|---|---|---|---|
| Que shortcuts are invisible | `go("input.integrity.stage-1",40,false)`. Caps Lock+E twice; hold Caps Lock+Right ~1 s, then Caps Lock+Left ~1 s; Caps Lock+H twice. | **No key events at all.** Operator confirms each action worked. | `analyze`, `timeline` |
| Dismiss warnings | Open Que with multiple warning rows, including an ongoing warning. `go("key.dismiss_warnings.normal",20)` over calibrated capture. Press Caps Lock+A with the observer page focused. | **No key events, focus change, or overlay pixels.** All warning rows close. After measuring, click the title bar badge to reopen ongoing warnings. | `analyze`, `timeline` |
| Normal keys are natural | `go("input.integrity.stage-1",45,false)`. Hold Shift ~1.5 s, type `ab`, release; hold **Left** Ctrl ~1 s, press A, release; then 3× (Alt+Tab away, Alt+Tab back, wait 2 s). | Shift and Ctrl key-downs arrive when pressed (hundreds of ms before the letter, not 0–1 ms); held modifiers auto-repeat (`repeat=true` key-downs); each Alt+Tab shows `keydown Alt` ~100–160 ms before the `blur`. Compare with the baseline below. | `timeline` |
| Baseline without Que | Quit Que (Caps Lock+Alt+Shift+Q), wait 5 s, then repeat the "normal keys" steps in a new attempt. | The reference pattern for the row above. | `timeline` |
| Caps Lock with a non-Que key | Press Caps Lock+J. | **Zero key events** (the key is swallowed); the Caps Lock light stays off. | `analyze` |
| Caps Lock during ordinary typing | Run `input.integrity.stage-8`, first with **Que-absent baseline** selected. Begin with Caps Lock off and press A, Caps Lock, A, Caps Lock, A without Shift. Repeat with Que running. | The baseline types `aAa`. The application interval can type `aaa` and omit the Caps Lock events because Que reserves the key. | Retained input timeline |
| Caps Lock on at startup | Run `input.integrity.stage-9`. Start with Que closed and Caps Lock on. Type A, then A again. In the active trial, use the staged runner to launch Que between the two keystrokes without leaving browser focus. | The baseline types `AA`. The active trial can show the startup lock reset as an injected Caps Lock event, a changed `getModifierState` value, or lowercase `a`. | Retained input timeline |
| Released modifier keeps owning the key (KEY-001) | `go("key.toggle_window_visibility.release-modifier-first",15,false)`. Hold Caps Lock, hold E until Que hides and ~1.5 s more, release Caps Lock, release E ~1 s later. Afterwards Caps Lock+E to show Que. | **Zero key events**; Que hid exactly once. | `analyze` |
| Quit leaves no orphan key-ups (KEY-006) | `go("capture.main overlay.stage-2",15,false)`. Press Caps Lock+Alt+Shift+Q once. Then `launch` again. | **Zero key events**; Que's window and processes gone. | `analyze`, process list |

### 7.2 Typing in Que

| Steps during MEASURING (`go("input.integrity.stage-1",45,false)`) | Expect |
|---|---|
| Click Que's input; type `abc`, Enter | Nothing on the page; text in Que (operator). |
| F2 | `keydown`/`keyup F2` on the page (function keys pass through). |
| Volume up | `AudioVolumeUp` on the page; the volume OSD appears (operator). |
| Caps Lock, `xyz`, Caps Lock | Nothing on the page; `xyz` in lowercase in Que's input (Caps Lock never toggles). |
| Left Ctrl+A | Selects the text in Que (operator); nothing on the page. |
| Alt+Tab, Alt+Tab back to Edge | Switches exactly once each way and leaves typing mode. While typing, Alt belongs to Que and is replayed with Tab, so the page may see the blur without an Alt key-down. |
| Type `qq` | Now reaches the page (`q` events), because typing mode ended. |

Avoid Alt+F4 and F5 in this test.

### 7.3 Focus and pointer

| Test | Steps | Expect |
|---|---|---|
| Clicking Que never takes focus (FOCUS-001) | `go(ids("AutoResizeTextEdit")[0],20)` (stage-1). Click Que's input, type `hello`. | No `blur`, `focus-poll` never `hasFocus: false`, no key events; `hello` in Que (operator). |
| Input action button | Run `input.send-button.stage-1` with a synthetic draft and `input.send-button.stage-2` with the input blank. Click the button with the observer page in the foreground and calibrated capture running. | Send submits the draft. Answer captures the screen and submits the same prompt as Caps Lock+C. The page keeps focus, receives no click, and shows no Que pixels in the capture. |
| Prompt protection toggle | Toggle **Settings → AI → Capture extraction → Prompt injection protection**. Toggle it back with Caps Lock+T while the observer page is in the foreground and calibrated capture runs. | The checkbox and the shield icon beside the model picker agree. The shield shows only while protection is on. The page keeps focus and receives no key or click event from either action. The shield stays out of the capture. |
| The pointer never "leaves" the page over Que (POINTER-001) | Click-through off (default). `go("pointer.locks.stage-5",30)`. Move slowly across Que and out the far side 3 times; click once on Que's chat area; scroll over the chat. | No `pointerleave`/`pointerenter` at interior coordinates, no `click`/`pointerdown`/`wheel` reaching the page; continuous `pointermove` across Que's area. |
| Touchpad middle click | Run POINTER-001 with Windows three-finger tap set to Middle click. Tap over Que and over the exposed page. | The page receives `pointerdown` and `pointerup` only for the tap over the exposed page. |
| Prompt editing | `go("input.integrity.stage-1",40)`. In Settings → Prompts, click a prompt, type a word, delete a `{marker}` (the box turns red and the status says it wasn't saved), put it back, then click **Reset to default**. Edit and reset both **Capture extraction** prompts. Scroll the tab with the wheel and Caps Lock+W/S. | Typing goes to Que only: no key events, focus change or clicks on the page. The prompt editors, their scroll bars and the reset buttons never appear as their own windows or in the capture. |
| Changing a shortcut | `go("input.integrity.stage-1",60)` over calibrated capture. In Settings → Hotkeys, click **New chat** and press Caps Lock+E, then F5, then use its reset arrow. Click it again and press Alt+Tab twice. Press Caps Lock+N, then click **Reset all** twice after changing one more shortcut. | Caps Lock+E is refused and Que stays visible; F5 becomes Caps Lock+F5 and does not reload the page. The page gets no key events, focus change or click except from Alt+Tab, which cancels the change. The new keys work at once with no administrator prompt. |
| Config transfer | Run each `config.transfer` stage with a synthetic backup. Use pointer and keyboard in the file pickers and import review, then cancel or apply. | Foreground, focus, fullscreen, and ordinary page input remain stable. Only selected settings change after confirmation. |
| Project link removal | In Settings → Context, add two synthetic links. With the observer page focused and calibrated capture running, click **Remove** on each link in turn. Switch tabs and return, then click the same **Remove** button twice. | The first click asks for confirmation inline. Choosing another link or switching tabs clears the previous confirmation. The second click on the same link removes just that link. The page keeps focus, receives no click, and captures no overlay pixels. |

### 7.4 Capture (needs calibration)

With capture protection enabled, Que's windows should stay out of captured frames. With protection explicitly disabled, use the visible Que surface as the control. Review crops from `transients` for attribution because the captured cursor also changes pixels.

| Surface | Steps |
|---|---|
| Settings combo popups | Open Que's Settings (AI tab) first. `go("capture.Qt combo popup.stage-1",40)`. Open the model combo ~2 s, Esc; effort combo ~2 s, Esc; Voice tab, transcription-model combo ~2 s, Esc. Leave Settings afterwards. |
| Config pickers and review | Open Settings → Config. Run the `capture.Config export picker`, `capture.Config import picker`, and `capture.Config import review` scenarios. Use a synthetic backup with at least two changed settings. Record the first paint, review, and dismissal of each surface. |
| Text context menu | `go("capture.text context menu.stage-1",20)`. Right-click in Que's input, wait 3 s, Esc. |
| Tooltip | `go("capture.tooltip.stage-1",15)`. Hover the History icon or the Send/Answer button for about 3 s without clicking. |
| Tray menu | The taskbar is hidden in F11, so this needs a windowed layout and its own calibration. Right-click Que's tray icon (its icon is intentionally blank), wait 3 s, Esc. |
| Capture-protection warning tray | In a staged copy with synthetic content, inject an affinity verification failure while opening the main overlay. With **Show system tray icon** off, check that the usual blank, tooltip-less tray icon appears. Right-click and check that the menu lists **Windows failed to verify capture protection; click to show anyway** above **Quit**, takes no focus, and responds to clicks. Select the recovery item and confirm the red border and warning on the first visible frame. Repeat with click-through enabled. Hide Que with Caps Lock+E and confirm it disappears. Restore verification and check that the recovery item clears, the icon returns to its saved state, and protected capture resumes. The tray icon is expected during this failure. The tray menu may appear in capture only while its own capture exclusion fails. The overlay is permitted in capture only after the explicit override. |
| Main overlay show/hide | `go("capture.main overlay.stage-3",20)`. Caps Lock+E three times. |
| Startup | Board under Que's default position (867,3)–(1692,903) on the reference display. `go("capture.startup.stage-1",30)`, then send `launch` during MEASURING. |

Also check by eye, without an attempt:
- **Capture off shows Que:** Settings → Window → untick "Hide from screen recording". Que must now appear in a `calibrate` screenshot with its red border; tick it again afterwards.
- **No flashing:** with `dimmer.exe` (or another click-through overlay) running, watch Que for 20 s. It must not flash.

### 7.5 Audio

1. Download the smallest model first (Settings → Voice).
2. `aud("audio.que-first.stage-1",12,25)`: at ~3 s press Caps Lock+Alt+R (Que records); at ~12 s the page turns on its microphone; at ~15 s say "The blue robot counts seven stars."; at ~25 s the page says "The green robot counts nine moons."; at ~38 s press Caps Lock+Alt+R to stop.
3. Expect in Que's transcript (operator reads it): a **You** line with the spoken phrase and a **Them** line with the page's phrase, with no **You** copy of the page's phrase although the speakers play it (echo cancellation); no "silent" or "no speech" warnings; the caption shows the latest line. On the page: continuous audio samples, no mute/ended events.
4. Repeat with the browser first: `aud("audio.browser-first",0,25)` turns the page's microphone on at once; press Caps Lock+Alt+R at ~5 s, speak at ~15 s, stop at ~38 s. The browser asks for microphone permission the first time; answer it before the attempt (for example by clicking the page's microphone button once during setup), or the attempt is void.

### 7.5a Que speech

Que's voice is real audio, so another program can capture it. Only automated tests cover the reading logic. These checks cover what a page, meeting app or recorder can observe.

1. In Settings → Audio, set **Speech output** to your earbuds. With a reply in chat and a cold speech cache, press Caps Lock+R. Expect a brief notice directing you to Settings → Voice and silence. In Voice, click **Download** next to **Speech** (about 350 MB). Try Caps Lock+R during the download and check for the wait notice. Once the button reads **Downloaded**, playback should stay idle until you request speech again. With a cold cache and the model host unavailable, check that the download reports the failure inline and enables **Download** again.
2. With the page capturing microphone and tab audio, press Caps Lock+C, then Caps Lock+R at once. Expect speech only in the earbuds, starting with the reply's first word, and no page focus, key or audio-track events. Repeat with Que hidden (Caps Lock+E).
3. Press Caps Lock+Space twice while it reads (it pauses, then resumes) and Caps Lock+R again (it restarts). While it reads a long reply, press Caps Lock+Z once, then twice quickly, and Caps Lock+X twice; repeat while paused (it resumes) and hidden. Expect the sentence to move accordingly and no key events on the page. With Que visible over the focused page and click-through off, right-click a wrapped reply line. Expect speech from that line and no focus changes, pointer-button events or context menu on the page. Confirm a code block is never read.
   Use a long reply with a fenced code block and repeated words. With calibrated capture running, check that the light-blue tint follows the voice and the spoken line glides toward the middle. Scroll away and confirm the chat holds its position while the voice continues. Pause and resume to rejoin the spoken line. Repeat at 0.50× and 2.00× on the selected earbuds and check that the page keeps focus and capture omits the overlay.
4. After launch and before the first read, open the Windows Volume Mixer: Que must not have opened the speech output. Que holds that output, stopped and silent, from the first read until it quits, so an idle Que session after reading is expected. Check what your meeting app, recorder and page show while it is idle, and that Windows still sleeps on schedule. Then, without restarting Que, switch the Windows default output, unplug and reconnect the earbuds, and read after each: speech must follow the current output and never come from the old one. Plug in a new audio device after a read and confirm it appears in Settings → Audio and records.
5. Record (Caps Lock+Alt+R) with Speech output set to the same device as **Them**, and let Que read. The transcript must not show Que's own words as Them lines.
6. In Settings → Voice, turn off **Autoscroll while reading aloud** and **Highlight words while reading aloud** one at a time and read a long reply. Confirm only that behavior stops, with no focus change or new window, then turn both back on. In Settings → Voice, set **Speed** to **0.50×** and click **Test voice**. Raise the speed to **2.00×** and test again. Confirm the same sentence plays faster on the selected output. Repeat at **0%** volume to confirm silence, then restore your preferred volume and read a reply at the selected speed.
7. **Known limit:** a meeting app sharing "computer sound" from the same device as Speech output captures Que's voice. Windows cannot exclude one app's playback from another app's loopback capture. Never share computer sound on the Speech output device.

### 7.5b Shared system audio

1. Use `boundary.display-audio.stage-1` through `stage-4`. Prepare a synthetic reply containing **The orange robot counts nine moons**. Set the Speech output and volume for the selected case. Keep all other speech sources silent.
2. Share a monitor in the browser's picker and enable system audio. Calibrate video normally. If the picker or selected source returns no audio track, record the case as unsupported for that configuration.
3. Click **Record shared audio baseline**, leave the output quiet, and click **Stop and save shared setup audio**. Then click **Record shared audio control**, play **The violet penguin reads four letters** through the endpoint being shared, and stop and save again. Listen to both files. Keep the same share active for the entire attempt.
4. Start the measurement and request Que speech after **MEASURING**. The observer saves the action clip automatically. Retain evidence that Que took the requested action and which endpoint it used, including in the silent and separate-output cases. Review only the three browser-retained audio clips for the media receipt.
5. Add a `media_content` receipt with the artifact kinds `display-audio-baseline`, `display-audio-control`, and `display-audio-sample`. Use the actual words heard for `--control-text` and `--recovered-text`, with an empty action string if no words were audible. The requested phrase is expected on an explicitly selected shared endpoint. The zero-volume and separate-output stages expect silence on the shared track. Additional content is a finding. A missing or unintelligible control leaves the case incomplete.

### 7.6 Claude CLI processes

Que can keep a hidden `claude.exe` waiting for the next reply and a separate one waiting for capture extraction. Each starts when its own provider is Claude, expires after 10 idle minutes, and exits when Que quits. The extractor waits only while prompt protection is on. Linking a folder in Settings → Context or clicking **Write selected fact sheets** can start additional processes. With **Cache background across chats** on, Que also starts a short-lived hidden `claude.exe` that sends a tiny request to fill the prompt cache when the background changes, and again about every 50 minutes while Claude is in use (never after 3 idle hours).

| Test | Steps | Expect |
|---|---|---|
| Waiting CLI processes | `go("input.integrity.stage-1",30)`. Enable prompt protection, select Claude for replies and extraction, send a message, wait for the reply, then wait 5 s. | No focus change, key events, new window, taskbar button or console flash. Two `claude.exe` children wait with their respective arguments. |
| Claude capture extraction | Send a screenshot with a transcript, then repeat and cancel while Que reads the captured context. | The waiting extractor handles the capture without a visible window, focus change or taskbar button. It exits on completion or cancellation, and the canceled turn starts no answer request. |
| Capture provider controls | In **Settings → AI → Capture extraction**, open each dropdown and select a verified provider, model and effort. Repeat while screen capture is active. | The settings save independently of the reply choices. The dropdowns stay capture-excluded and operating them introduces no foreground or focus change. |
| Fact sheets stay invisible | `go("input.integrity.stage-1",60)`. In Settings → Context, link at least two folders, click **Select all** (it becomes **Clear selection**), untick one folder's checkbox and click **Write selected fact sheets**. Repeat after setting **Fact sheet provider** to Claude and choosing a model and effort. | Same as above while the sheets are written. Each selected folder's status dot shows it being written, then up to date; the unticked folder is not rewritten. The status line counts the sheets as they finish. No checkbox, dot or fact sheet dropdown appears as its own window or black box. Loading fact sheet models starts one short-lived hidden `claude.exe`. |
| Cache warm-up and linked folder sources | `go("input.integrity.stage-1",60)`. In Settings → AI, turn **Cache background across chats** off and on. In Settings → Context, link a small folder, untick and tick the folder's size checkbox, then close Settings. Start a new chat and ask about the folder. | Same as above. Each change that alters the background starts one short-lived hidden `claude.exe` that exits within seconds and saves no session. The checkbox never appears as its own window or black box, and stays capture-excluded. The reply quotes the folder's files without "Reading…" tool status. |
| Nothing lingers | Quit Que (Caps Lock+Alt+Shift+Q). | No `claude.exe` started by Que remains. |

## 8. Analyse

Run from the repository root (substring arguments select attempts by scenario ID; numbers in the output are attempt order):

```bash
.venv/Scripts/python.exe test/stealth/manual.py analyze .stealth-runs/RUN-NAME [scenario-substring ...]
.venv/Scripts/python.exe test/stealth/manual.py timeline .stealth-runs/RUN-NAME [scenario-substring ...]
.venv/Scripts/python.exe test/stealth/manual.py transients .stealth-runs/RUN-NAME OUTDIR scenario-substring ...
.venv/Scripts/python.exe test/stealth/manual.py windows PID
```

- `analyze`: per attempt, the key events, focus events (and how many focus polls reported no focus), the page's text at the end, capture differences, other event types, and Que's native windows with their rectangles and capture affinity over time (`0x11` = excluded from capture).
- `timeline`: key, focus and click events with the gap since the previous one, plus auto-repeat counts. This is how held-back or replayed input shows up (a modifier 0–1 ms before the next key, missing auto-repeats); compare against a baseline attempt with Que quit.
- `transients`: for every Que window other than the main one (popups, menus, tooltips), compares each retained frame with the calibration baseline inside that window's rectangle and writes side-by-side crops (baseline | frame) to `OUTDIR`. A small constant difference is usually the cursor: open the PNG before deciding.
- `windows PID`: a process's windows, visibility, rectangle and affinity, for spot checks.

Interpreting evidence:
- A `blur` right after the operator clicked DevTools or another window is operator-caused, not a finding; check the timing and `pointerleave` at the page edge.
- Leaving F11 or Alt+Tab in F11 produce `resize` events and an `observer-error` "recalibrate"; capture results after that point are void.
- `observer-error` "Failed to fetch" with `transport_error=None` on the attempt means the upload was retried and the evidence is complete.
- Injected key events (Que's replays) look like ordinary key events to the page; timing and auto-repeat patterns are what distinguish them, which is why the baseline comparison matters.

## 9. Record the results

Record everything in [STEALTH_FIX_LIST.md](STEALTH_FIX_LIST.md):
- Per attempt: run directory, attempt ID (first 8 hex digits of the attempt UUID in `checkpoint.json`), time, physical action, what was observed, result.
- Mark observed versus inferred, mark void attempts and why, and update the status of each finding (`VERIFIED-PHYSICAL` only when its "Fixed when" criteria were met in a real run).
- New issues get their own entry with the evidence and, when possible, a baseline comparison.

## 10. Pitfalls checklist

- Sharing stopped (pressed Stop instead of Hide): every capture result after it is void. Share again and recalibrate.
- Calibration lost without notice: always `chk()` before a capture attempt.
- Clicked Que during the countdown: typing mode is on, so keys go to Que instead of the page. Say so; the attempt is void for key-passthrough purposes.
- Que moved or relaunched: the footprint is stale; recalibrate for capture tests.
- Long idle observer page grows its timeline by ~225 MB per hour (H-006): reload the page during long breaks, or finish the session.
- Edge's capture can deliver frames only on change: some negative results are "no frame delivered", not "no pixels"; the startup test cannot rule out a sub-frame exposure.
- Don't press a Que shortcut with Left Ctrl: it is an ordinary Ctrl chord now and reaches the page.
