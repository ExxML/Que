<div align="center" markdown="1">

<img src="src/assets/que.ico" alt="Que Icon" width="128" height="128">

# Que

![Windows](https://img.shields.io/badge/Windows-0078D4?style=flat&logo=windows&logoColor=white)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?style=flat&logo=python&logoColor=white)
![PyQt6](https://img.shields.io/badge/PyQt6-41CD52?style=flat&logo=qt&logoColor=white)
[![Gemini API](https://img.shields.io/badge/Gemini-API-4285F4?style=flat&logo=googlegemini&logoColor=white)](https://aistudio.google.com/apikey)
[![Claude Code](https://img.shields.io/badge/Claude-Code-D97757?style=flat&logo=claude&logoColor=white)](https://claude.com/claude-code)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-orange.svg)](LICENSE)
[![CI](https://img.shields.io/github/check-suites/ExxML/Que/main?label=CI)](https://github.com/ExxML/Que/actions?query=branch%3Amain)

</div>

## Setup

### 1. Install and run

Needs Windows and Python 3.13.

```powershell
git clone https://github.com/ExxML/Que.git
cd Que
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python src/que.py
```

Click **Settings** in Que's title bar. Settings save automatically.

### 2. Connect an AI (Settings → AI)

- **Gemini:** paste a [Gemini API key](https://aistudio.google.com/apikey). It is stored encrypted for your Windows account. **Test key** checks it (uses a little quota).
- **Claude:** install [Claude Code](https://claude.com/claude-code), run `claude auth login` with your Claude subscription, then press **Check connection**. **Default directory** gives Claude read-only access to a project folder.
- Pick the **default model** and **effort**. The selectors below the chat input override them for the current chat.
- **Presets** (optional): save up to 10 model + effort pairs, such as fast and detailed, and switch with **Caps+1** to **Caps+0**.

### 3. Give it your background (Settings → Context)

Everything here is sent at the start of each new chat, so edits apply to your next chat.

- **Instruction:** what the chat is for, e.g. "This is a technical discussion. Answer concisely."
- **Role and meeting details:** paste the role description, company, team, participants and format.
- **Documents:** upload your resume, cover letter and talking points (PDF, .docx or text).
- **Resume details:** link each resume item to its project folder or notes so Que can explain it in depth.
  - **Name each link by copying the resume bullet** (or its key phrase or the project name + tech stack) and include the technologies, so the AI matches questions to the right project.
  - For each linked folder, Claude writes a **fact sheet** once, and new chats start from it instead of rereading files. The dot beside a folder shows whether its fact sheet is up to date. Select folders and press **Write selected fact sheets** after the project changes.
  - Gemini uses the fact sheet, or the folder's README if there is none.

### 4. Set up audio (Settings → Voice and Audio)

- **Voice:** download a **transcription model** (runs locally, never uploaded; larger is more accurate but slower). Optionally download the **speech voice** (~350 MB) to have replies read aloud.
- **Audio:** pick **You** (your microphone), **Them** (the speakers or headphones the call plays through) and **Speech output** (where Que reads aloud, e.g. your earbuds). Don't share "computer sound" from the speech output device, so read-aloud replies stay out of the call audio. Speakers work too: Que removes the Them audio from your microphone, so the call doesn't show up as You.

### 5. During a call

1. Press **Caps+Alt+R** to start transcribing both sides of the call.
2. When a question comes up, press **Caps+C**. Que takes a screenshot, adds the new transcript and answers in the right format: behavioural, resume, concept, brainteaser, coding walkthrough (clarify, brute force, optimize, code, dry run, complexity) or system design. For a follow-up, hint or pushback, it answers only what changed.
3. To steer it, type a note first (the question, a hint or "system design"). **Caps+F** lets you type into Que while the other app keeps focus. **Caps+C** sends the note with the answer.
4. Read the reply, or press **Caps+R** to hear it.

Every shortcut starts with **Caps Lock**, which never toggles while Que runs. Shortcut keys aren't passed on to other apps. These are the defaults; change any of them in Settings → **Hotkeys**.

| Shortcut | Action |
|---|---|
| **Caps+E** | Show / hide Que |
| **Caps+Alt+R** | Start / stop transcribing audio |
| **Caps+C** | Screenshot + answer the latest question |
| **Caps+V** | Answer the latest question without a new screenshot |
| **Caps+G** | Suggest a follow-up question or remark to keep the discussion going |
| **Caps+D** / **Caps+Shift+D** | Add a screenshot to the next message / remove the most recently added screenshot |
| **Caps+F** | Focus typing into Que / release focus typing back |
| **Caps+\`** | Stop the reply |
| **Caps+W** / **Caps+S** | Scroll up / down |
| **Caps+Arrows** | Move Que |
| **Caps+Alt+W/A/S/D** | Resize Que |
| **Caps+Alt+X** | Toggle click-through |
| **Caps+R** | Read the newest reply aloud / start over |
| **Caps+Space** | Pause / resume reading |
| **Caps+Z** / **Caps+X** | Previous / next sentence while reading |
| **Caps+1** … **Caps+0** | Switch to a preset |
| **Caps+T** | Toggle prompt injection protection |
| **Caps+N** | New chat |
| **Caps+H** | History |
| **Caps+A** | Dismiss warnings |
| **Caps+Alt+Shift+Q** | Quit |

**Right-click** a line of a reply to read aloud from there.

### Good to know

- **Prompt injection protection** (on by default, Settings → AI → **Capture extraction**): a separate request reads screenshots and transcripts first, so text planted on screen can't hijack the reply. You can pick its provider and model there. A shield icon beside the model picker means protection is on.
- **History:** completed chats are saved locally and can be resumed from the sidebar with the model and effort they last used. Delete one with its × button or the Delete key (press twice). Stopped or failed replies aren't saved.
- **Admin apps** (Settings → Window): turn on **Allow shortcuts in admin apps** so shortcuts also work in apps like Task Manager. Que then asks for administrator permission when it starts, so start Que before other apps.
- **System tray icon** (Settings → Window): optional. Without it, use **Caps+E** and **Caps+Alt+Shift+Q**.
- **Hotkeys** (Settings → Hotkeys): click a shortcut and press its new keys. Caps Lock always stays the first key. The arrow beside a changed shortcut restores its default, and **Reset all** (click twice) restores every one.
- **Prompts** (Settings → Prompts): edit any text Que sends to the AI. Keep the `{markers}`.
- **Storage** (Settings → Storage): delete saved screenshots to free space.
- **Config** (Settings → Config): export your settings to a backup, or import selected ones from it.
- **Privacy:** chats, screenshots, transcripts and settings stay in `src/data/`, which Git ignores. Audio is transcribed on your computer. Only your messages, screenshots and transcripts go to the AI provider you chose.

## Scripts

### Build a standalone .exe

```powershell
pip install nuitka==4.1.1
python -m nuitka --mode=standalone src/que.py
```

Produces `que.dist\que.exe`. Keep the whole `que.dist` folder together.

### Run desktop integration tests

```powershell
pip install -r test/requirements-capture.txt
python test/run_stealth.py --mode desktop
python test/run_stealth.py --mode desktop-status
```

Runs real Chrome and Edge screen-sharing sessions with Que open and checks the results. `desktop-status` shows the latest result. Needs an unlocked desktop.

### Run browser integration tests

```powershell
python test/run_stealth.py --mode offline
```

Runs Que alongside real browsers and checks how they interact.

### Manually test Que in a browser

```powershell
python test/manual_site/serve.py
```

Open <http://localhost:8765/>, start Que, and work through each tab's tests.

### Run screen capture compatibility tests

```powershell
mkdir .stealth-runs -Force | Out-Null; '{}' | Set-Content .stealth-runs/capture-config.json
python test/run_capture_audit.py run --config .stealth-runs/capture-config.json --apps chrome-local,edge-local --output .stealth-runs/capture-local
```

Runs screen capture sessions in Chrome and Edge with Que open. For other apps, see the [test docs](test/CAPTURE_AUDIT.md).

### Run CI

```powershell
python test/run_ci.py static
python test/run_ci.py
```

`static` runs lint and type checks (~10 s). With no job name it runs everything CI runs (~10 min).

### Rebuild the hook DLL

```powershell
python native/build.py
```

Needed only after changing `native/que_hook.c`. Needs MSVC or gcc. Commit both files.

<br>
<hr>
<br>
<div align="center">
    <small>🤫</small>
</div>