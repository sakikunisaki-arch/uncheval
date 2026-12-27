# UnCheval

English | [日本語](README.ja.md)

## Overview

UnCheval is a desktop app for editing in DaVinci Resolve Studio together with an LLM that runs on your side (LM Studio, for example). Without sending your program to any outside service, it does three kinds of work.

| Page | What it does |
| --- | --- |
| **Digest** | Makes a draft of a short version, in the length you ask for, from a finished program, and lays it out in Resolve as a new timeline. |
| **Sort footage** | Sorts footage into "Keep", "Review" and "Drop". No footage is deleted. You decide. |
| **Chat** | Edits the open timeline as you ask in your own words. Before a change, it shows what will change and how, and asks. |

The frame rate, resolution and scan type of a new timeline **follow the source you use**. It works as it is even if every project has different settings.

The window is in **English or Japanese**. A new installation starts in English.

**UnCheval is made for Windows and macOS.**

> **Only some actions have been checked on macOS.** With macOS 27.2.1 and DaVinci Resolve Studio 21.1.2, we checked removing silence, editing clips with changed speed, and cutting by speaker in 24.000 fps (non-drop-frame) footage, all from the chat. Everything else was checked on Windows 11. See "[Known limits](#known-limits)".

## Requirements

| Item | Details |
| --- | --- |
| OS | Windows 11, or a Mac with Apple silicon (macOS 14 or later). On macOS, only some actions have been checked, with 27.2.1. Some of the parts it needs do not exist for Intel Macs. |
| DaVinci Resolve | **Studio 21.1 or later** (checked with 21.1.2). In Preferences → "System" → "General", set "External scripting using" to "Local". |
| LLM server | LM Studio or another server with an OpenAI-compatible API. A context length of 16,000 tokens or more is recommended. If the model can read images, it also rates the picture and the strength of on-screen text. |
| uv | Sets up the parts. Install it first, as described in the [official guide](https://docs.astral.sh/uv/). Python 3.12 is used; uv gets it if you do not have it. |
| WebView2 Runtime | Shows the window. It comes with Windows 11. |
| Transcription | Turns the audio into text. An NVIDIA GPU with 6.5 GB or more of free memory makes it faster. Without one it runs on the CPU, and so it does on a Mac. The parts and the model need about 5 GB of disk space. See "[Transcription](#transcription)". |
| sibling MCP server ([`UnCheval-DaVinci-MCP-Server`](https://github.com/sakikunisaki-arch/UnCheval-DaVinci-MCP-Server) 0.3.0) | Chat starts this server with write access by default (`RESOLVE_MCP_ALLOW_WRITE=1`). Set it to `"0"` in `mcp_env` to request read-only access on a compatible server. Needed for placing, moving, trimming and deleting clips in the chat. It is not part of this repository. Put it next to this folder. The app starts without it, and everything else works. |

The first start needs an internet connection to download the parts.

## Starting

### Windows

1. The first time, double-click `start_win.bat`. It sets up the parts that are missing, makes a shortcut "UnCheval" in the same folder, and opens the app.
2. From then on, you can open the app from the shortcut. You can also copy it to the desktop or pin it to the taskbar.

If you move the folder, run `start_win.bat` once more. It makes the shortcut again.

No browser is used. The port is a free one chosen at every start, so it does not collide with other apps.

### macOS (only some actions checked)

Double-click `start_mac.command`. It sets up the parts that are missing and opens the app. If it does not open, first run `chmod +x start_mac.command` in the Terminal. Only on Windows does the app ask before the window is closed during a job.

## First settings

Open "Settings" at the top right (Ctrl + ,).

1. **Language** — Choose English or 日本語 for the window. The instructions to the model, the reasons, the summary and the markers are in this language too. The language spoken in the program is chosen separately when you start a job.
2. **Model** — If authentication is turned on in LM Studio, paste the API token. Choose the model and press "Save and check the connection".
   If you choose no model, the loaded one is used. The app never loads a model by itself.
   "Context length" under "Details" is 16,384 tokens at first. If you loaded the model with a longer one, increase it here too to make use of it. If the model has a shorter one, that is used.
3. **Connection to Resolve** — If it is connected, there is nothing to do.
4. **System prompt** (optional) — Write what the model should always keep to, separately for the digest, for sorting and for the chat. It is added to the built-in instructions, which you can read there, and is used from the next job on. What is meant for one job only goes under "Notes for the model" of that job. If the two disagree, the notes win.

## How to use it

### Digest

1. Choose a clip and set the length. You can also set the number of cuts, the spoken language, and notes such as "Do not give away the ending".
2. Press "Make a draft". The model thinks in this order. The app fits the length to the frame.
   1. It reads the whole transcript, sums up the program and its theme, and thinks of an outline that suits it. Every scene in the summary gets a place in the outline.
   2. It searches the transcript for places that can tell each part of the outline. For parts where it finds none, it searches again.
   3. If the model can read images, it looks at stills of those places and around them, to see which part of the outline they show.
   4. It chooses and orders the cuts along the outline. If a part was left out although there are candidates, the app adds or swaps a cut.

   The summary is always shown under "Summary", below the map. Open "The outline made from this summary" in it to read the outline, with the numbers of the cuts that tell each part. To change the outline, write it under "Notes for the model" and start a new digest. If no transcript is used, there is no summary, and the choice is made by the pictures alone.
3. Improve the draft. Select a cut to adjust its In and Out, to reorder it or to lock it. You can also add cuts from the transcript on the right (or from the list of pictures, if no transcript is used).
   A cut whose In or Out you moved by hand is locked, and "Fit length" does not touch it. If you make a new draft, "Undo" brings the earlier one back.
4. Press "Send to Resolve" to see what will be made and what stays unchanged. Check it and press "Send" to create the new timeline. "Audio crossfade" and "Fade out at the end" are set in frames of the timeline.
   You can choose a frame rate other than that of the source, but the ends of a cut may then become 1 to 4 source frames shorter. The app tells you before it creates the timeline.
   A timeline with a non-drop-frame rate (24, 25, 30, 50, 60) cannot be made from a source with a drop-frame rate (23.976, 29.97, 59.94). Nor can a drop-frame rate be made from 24, 30 or 60. Resolve 21.1.2 placed the wrong part of the video, or stopped responding, when this was tried.
5. The app reads the new timeline back from Resolve, compares the position and length of the cuts and the settings with the plan, and shows the result.
   If something stops on the way and an unfinished timeline is left in Resolve, you see its name and a button "Delete the unfinished one".

### Sort footage

1. Choose the footage (hold Ctrl to choose several clips) and press "Judge".
2. Look through "Drop" only. You see the reason, the confidence, the words it is based on, and stills.
   Press `1` to keep, `2` for review, `3` to drop.
3. Press "Send to Resolve", check it and press "Send". You get a timeline with everything on it. Dropped parts become **disabled clips**, with the reason and the source timecode in markers. A closed-up version without them can be made too.
4. If you have a timeline that a person finished, "More actions" → "Compare with a finished edit" shows **whether a shot that was used would have been dropped**.

So that not too much is dropped, the following goes under "Review" or "Keep", never under "Drop". The first two limits can be changed in "Settings against dropping too much".

- Parts with a confidence below 70%
- Parts shorter than 2 seconds (handles of 1 second are also kept on each side of what is dropped. Both lengths can be changed in the details on the right after the judging)
- Parts the model did not judge, and parts without a reason
- Retakes and repeats whose remaining take cannot be found (if you drop the remaining take yourself, the other one goes back to "Review")
- Parts without speech whose picture was not looked at, or whose picture is good
- Parts with speech where only the picture is bad

### Chat

Ask for edits of the open timeline in your own words, such as "Delete the second clip" or "Make a short excerpt of this program".

- Before a change, the app shows the clips, the linked audio, and what will change and how, and asks. If you choose "Do not run", the changes planned after it stop too.
- Clips are **placed and moved** only if the whole target is free. The app does not overwrite, and it does not place part of a clip. Placing one directly after another clip is fine.
  The tracks that take the linked audio are checked too. If a single frame overlaps, or the target or the source cannot be read, the app gives the reason and does not run it.
- Placing and moving between drop-frame rates (23.976, 29.97, 59.94 and so on) and non-drop-frame rates (24, 25, 30, 50, 60 and so on), and with sources whose frame rate is unknown, is not run.
  Audio files have no frame rate of their own, so they can go on either kind of timeline. The frame rate of Text+ and of clips whose source is gone from the media pool cannot be checked. Move them in Resolve.
- When you ask for **cuts by speaker** ("Cut only the interviewer's voice", for example), the model guesses who is speaking from what is said. It does not tell voices apart, so it may choose another person's words. Check the target before you agree.
- Placing and moving **stills** is not supported in the chat. If you ask for it, the app gives the reason and does not run it. Do it in Resolve. Stills cannot be chosen in the digest or in sorting either.
- After you agree, the app reads the target and the frame rate once more right before it sends the command. If they differ from what you were asked about, it stops.
- If you name no range, the source is placed from its In to its Out point (all of it, if there are none).
- An extension that would overwrite another clip is refused before approval. A ripple delete also cuts clips on other tracks at the same time, so those are shown as well. If there are markers in the time that is closed, the app tells you first.
- Deleting video also deletes the linked audio. If you want to keep the audio, say so.
- Linked clips are trimmed by the same amount, picture and sound. The offsets of J-cuts and L-cuts stay as they are. If one of the sources is too short, all are extended only as far as possible, and the app tells you first. To trim only one of them, write "leave the linked clip as it is".
- Placing, moving and trimming that involves a locked track is not run, because only the picture or only the sound would change. For a delete, the app tells you first about clips that remain on locked tracks and about what will not move in a ripple.
- Speed changes are temporarily disabled. If a request includes a speed change, none of its other properties are applied. For moves, trims and deletions, the app compares source and timeline durations and warns before editing clips that may have been retimed or reversed. Variable speeds that average out to normal can go undetected.
- Built-in titles, generators and subtitles cannot be trimmed from the chat. Do it in Resolve.
- After a change, the app reads the timeline again and shows what really changed. If something failed, you can see whether part of it was changed. Reasons returned by the server are kept apart under "Description by the server".
- If the connection is lost, the time runs out or you press "Stop" after a command was sent, you see "This may already have been carried out". **The same command is not sent again.** The changes after it stop too. Check in Resolve.
  Before the next change, whatever your settings, the app says that the result of the earlier one is not known, and asks.
- To choose from a whole long program, the digest and sorting pages are more reliable. In the chat, the model may not be able to hold a long transcript at once.

### Export

"More actions" ("…") → "Export as CSV" saves the list of cuts or verdicts, for spreadsheets and statistics.

### Transcription

The audio is transcribed with Whisper large-v3. It runs on this computer only, and neither the audio nor the text is sent anywhere. The transcription of Resolve is not used.

- In the digest and in sorting, it is made when the job starts. In the chat, it is made when a transcript is read.
- A 25-minute program takes about 1 to 3 minutes on a GPU and about 6 to 8 minutes on a CPU, including reading the file. If the GPU has less than 6.5 GB of free memory, the CPU is used. This can happen when an LLM is already loaded. If you are in a hurry, unload the LLM before you start.
- The result is kept, so the same file is not transcribed twice. It is deleted once you have deleted all the jobs that used it.
- Choose the language of the program under "Spoken language" before you start. "Detect automatically" is chosen at first in the English window, and Japanese in the Japanese one. If the detection gets it wrong, choose the language and start a new job.
- The first two channels are mixed and heard. If they are silent, the next two are used.
- Times tend to come out slightly early, so the end of each line is extended by 0.15 seconds. There is a little extra room before a voice.
- Names are sometimes wrong. Always check them before you use them in titles.
- It cannot transcribe sources that are not made of a single file, such as compound clips, or sources whose length differs from the file, such as subclips and clips with a changed frame rate. If separately recorded audio is linked to a clip, the audio inside the video file is heard.

The app never downloads the model (about 3 GB) by itself. On a computer that does not have it yet, run this once in this folder.

```powershell
.venv\Scripts\hf.exe download Systran/faster-whisper-large-v3
```

On a Mac, run this in the Terminal.

```bash
.venv/bin/hf download Systran/faster-whisper-large-v3
```

### Without a transcript

The app also works without a transcript. Turn off "Transcribe the audio and use it" before you start.

| Model | Digest | Sort footage |
| --- | --- | --- |
| Can read images | Makes a draft from stills chosen across the whole clip (up to 40). | Judges by stills (up to 96 at a time). |
| Cannot read images | Makes a **provisional draft** at equal intervals. Look at the pictures and replace the cuts. | It cannot judge, so everything goes under "Review". |

What is said is not known, so a cut may begin or end in the middle of a word. "Pictures" on the right lists stills of the source at equal intervals.

### Deleting jobs

"Delete" at the top deletes the record of the open digest or sorting. "Clear all" below the list on the left deletes everything in the list at once (jobs that are running and those under "Other projects" stay). Neither can be undone. The timelines created in Resolve and the sources stay as they are.

### Keyboard

| Action | Keys |
| --- | --- |
| Switch the page | Ctrl + 1 / 2 / 3 |
| Settings | Ctrl + , |
| Undo / redo | Ctrl + Z / Ctrl + Y |
| Move between cuts or parts | ↑ ↓ |
| Move by 10 parts (sorting) | Page Up / Page Down |
| Select several | Shift + ↑ ↓ |
| Reorder / remove / lock a cut | Alt + ↑ ↓ / Delete / L |
| Keep / Review / Drop | 1 / 2 / 3 |
| Back to the verdict of the model | 0 |
| Send / new line in the chat | Enter / Shift + Enter |

## When a server is missing

The app uses two MCP servers to talk to Resolve. It starts even if either is missing, and stops what cannot be done with the reason. "Settings" → "Connection to Resolve" shows whether they are connected.

| Missing | What does not work | What works |
| --- | --- | --- |
| sibling MCP server (`UnCheval-DaVinci-MCP-Server`) | In the chat: placing, moving, trimming and deleting clips, changing settings, transitions, markers, the playhead, tracks and bins, importing media, saving the project, switching timelines and pages | Digest and sorting. In the chat: looking at clips, transcripts, stills and timelines, and creating new timelines |
| Server that comes with Resolve | Reading clips and timelines. New drafts and "Send to Resolve" in the digest and in sorting. In the chat: transcripts, stills, creating timelines, placing, moving and extending clips | Viewing, improving and exporting saved jobs. Talking with the model. Other changes in the chat (the app says that it cannot check the effects, and asks whatever your settings) |
| Both (also when Resolve is not running) | All reading and changing in Resolve | Viewing, improving and exporting saved jobs. Talking with the model. Settings |

When `UnCheval-DaVinci-MCP-Server` is connected, the names and arguments of its tools are compared with those the app knows (the same signatures in 0.2 and 0.3.0). Editing tools that differ or that the app does not know cannot be used. Tools that only read can be used as they are.

## Rules for safety

**Duplicate the timeline before editing in chat and work on the copy.** With macOS 27.2.1 and the real Resolve 21.1.2, we checked that removing silence keeps other tracks in sync and that edits preserve existing speed changes, but not for every kind of timeline. We have yet to check whether trimming or deleting still images triggers unnecessary speed warnings. Check the result in Resolve before continuing.

- **It asks before changes.** By default, before anything that changes the project, it shows the target and what will change and how. You can change this in "Settings" → "Chat", but placing and moving clips, creating timelines, deleting, saving over, running scripts, and edits to clips flagged for possible speed changes are asked about in every setting.
- **Placing and moving is not run if it cannot be checked.** The target and the frame rate are checked again after you agree, right before the command is sent. The app cannot prevent a collision if someone changes the same place in Resolve in the moment between the check and the change. Do not touch Resolve while you are being asked or while a change is running.
- **Existing timelines and sources are not changed** (digest and sorting). Only timelines this app created can be deleted from its pages.
- **If "Live Save" is on in Resolve, changes are saved automatically.** That includes every change this app makes to the project. If you want to keep the original state, duplicate the project first.
  If Live Save is off, save in Resolve to keep the changes. You can also ask for it in the chat; the app asks you and then saves.
- **After a failure, it does not go on.** If an action fails or is not allowed, the ones planned after it stop too.
- **A command whose result is unknown is not sent again.** So that nothing is done twice, the app says "This may already have been carried out" and waits for you to check.
- **Nothing is sent outside.** The app only talks to servers on this computer or in your own network. If you enter an outside server, nothing is sent until you tick the box that allows it.
- The final judgment of the quality of pictures, and of whether they can be used, is yours.

## Known limits

Not checked yet

- It does work with a real local LLM. How good the drafts and verdicts are, and how long they take, is being tried now.
- The English window and the English instructions were checked with a simulated Resolve and LLM, not yet with a real local LLM. The English texts have not been reviewed by a native speaker yet.
- On macOS (27.2.1), only removing silence, editing clips with changed speed, and cutting by speaker were checked, all from the chat. Nothing else has been checked there yet. There is no start file for Linux.
- The positions of cuts by speaker were checked with the real Resolve only for 24.000 fps (non-drop-frame) footage. 23.976, 25 and 29.97 (drop-frame) fps were checked only in automated tests.
- What happens when the connection to Resolve is lost or times out was checked only in tests with simulated servers.
- That moves between kinds of frame rates are stopped was checked only with a simulated Resolve. That placing and creating timelines are stopped was also checked with the real one.
- The accuracy of the transcription was checked with one Japanese program. Other programs, other languages, the automatic detection of the language, macOS and GPUs other than NVIDIA have not been checked.
- Projects with stills have not been checked with the real Resolve. Resolve 21.1.2 crashed once, right after a script that imported and examined a still. The cause is not known.

Not possible

- Placing and moving video, and creating timelines, between drop-frame rates and non-drop-frame rates. The exception is sources of 25 and 50 fps, for which the digest and sorting allow a drop-frame rate.
  The two kinds are told apart by the number of the frame rate alone. 29.97 NDF also counts as a drop-frame rate here.
- Placing and moving stills (chat), and choosing stills (digest and sorting).
- Changing playback speed from the chat.
- Trimming built-in titles, generators and subtitles, and moving Text+ (chat).
- Preventing a collision if someone changes the same place in Resolve in the moment between the last check and the change.
- Keeping the conversations of the chat.

## Where the data is

`%USERPROFILE%\.uncheval` (`~/.uncheval` on macOS. You can open it from "Settings" → "Other")

| Name | Contents |
| --- | --- |
| `config.json` | Settings, including the API token. The token is never shown in the window or written to the log. |
| `jobs` | Records of digests and sortings, including the transcripts and the locations of the files. "Delete" in the window deletes them. |
| `speech` | Transcripts. They are deleted once all the jobs that used them are deleted. |
| `logs\app.log` | Log of the app |
| `logs\mcp-*.log` | Logs of the MCP servers |
| `window.json` | Position and size of the window |

Conversations of the chat are not kept. They are gone when you close the window.

## Troubleshooting

| What happens | What to do |
| --- | --- |
| The app does not open | Run `start_win.bat` (`start_mac.command` on macOS). If that does not help, look at the end of `logs\app.log`. |
| It does not connect to Resolve | Check that "External scripting using" is set to "Local" and that no dialog is open in Resolve, then press "Reconnect". |
| The chat says "Not available right now" | Look at the reason. Put the sibling MCP server (`UnCheval-DaVinci-MCP-Server`) next to the folder of this app, or set its place in "Settings" → "Connection to Resolve" → "Where the servers are", then press "Reconnect". |
| "This may already have been carried out" | Check in Resolve whether the change was made. If not, ask for it again. |
| The parts for transcribing are not installed | Close the window and run `start_win.bat` (`start_mac.command` on macOS). |
| A token is needed | Paste the token issued on the Developer page of LM Studio into "Settings" → "Model". |
| No model can be chosen | Load a model in LM Studio and start the server. |
| An unfinished timeline is left | Press "Delete the unfinished one". If there is no button, check the name in the list of timelines in Resolve and delete it if you do not need it. |
| It stops on the way, or answers are cut off | Set the context length to 16,000 tokens or more and load the model again. Also check "Context length" in "Settings" → "Model" → "Details". |
| It belongs to another project | A job is tied to the project it was made in. Open that project in Resolve. |

## For developers

The page is made of ES modules without a build step, the inside is FastAPI, and the window is pywebview (WebView2 on Windows). The page loads no outside files, so it works offline.

```
src/uncheval/
  desktop.py  shortcut.py  security.py   Window, shortcut, and what only this window may do
  app.py  events.py  config.py           What the page talks to, notifications, settings
  i18n.py  english.py                    Language, English texts (i18n.js and english.js in static/ likewise)
  llm.py  prompts.py  prompts_english.py Talking to the model, instructions (Japanese, English) and forms of answers
  mcp_bridge.py  contract.py             MCP servers (health, timeouts, reconnecting), check of tool names and arguments
  resolve_api.py  resolve_scripts.py     Reading and writing Resolve (through the server that comes with it)
  hearing.py  hearing_worker.py          Transcription (Whisper, in a process of its own)
  timecode.py  transcript.py             Frames and times, lines of the transcript
  digest.py  sorting.py  builder.py      Fitting the length, the three verdicts, creating and checking timelines
  jobs.py                                Course and records of digests and sortings
  agent.py  studio_tools.py  tool_policy.py   Chat, tools, rules for what has to be asked
  changes.py                             What a change in the chat will do, and what it did
  static/                                Page
tests/                                   Tests with a simulated Resolve, MCP servers and LLM
assets/icons/                            Icons (the .ico in it is the same as static/icon.ico)
```

Tests (they use neither Resolve nor LM Studio)

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

If the sibling MCP server (`UnCheval-DaVinci-MCP-Server`) is not next to this folder, the tests that compare with its code are skipped. If it is somewhere else, set the environment variable `UNCHEVAL_DAVINCI_MCP_SERVER_SRC` to its `src` folder.

### Languages

Texts are written in Japanese in the code, and the Japanese text is the key to the English one. Write `tr("{0} 件", n)` in Python and `` t`${n} 件` `` in the page, and add the English to `english.py` and `static/english.js`. `tests/test_language.py` tells you what is missing.

If the same Japanese needs a different English in another place, add `##` and a mark to the key. What follows `##` is never shown.

Roles and reasons ("導入", "言い直し" and so on) are stored as the Japanese words in every language, and translated where they are shown. This way, earlier records can still be read after the language is changed.

### Looking at the page only

This runs the app without its window. Open the address it prints in a browser.

```powershell
.\.venv\Scripts\python.exe -m uncheval --serve 0
```

Set the environment variable `UNCHEVAL_HOME` to a folder to keep the settings and records somewhere else, for trying things out.

## License

UnCheval is released under the MIT License. See [LICENSE](LICENSE).

The following parts and models are not included in this repository. They are downloaded from their own distributors during the setup, and their own licenses apply.

| Part or model | Used for | License |
|---|---|---|
| [Whisper large-v3](https://github.com/openai/whisper) (OpenAI) | Model for transcription | MIT (Apache 2.0 on its [Hugging Face page](https://huggingface.co/openai/whisper-large-v3)) |
| [faster-whisper-large-v3](https://huggingface.co/Systran/faster-whisper-large-v3) (Systran) | The model above, converted. The app uses this one | MIT |
| faster-whisper, CTranslate2, ONNX Runtime | Transcription | MIT |
| PyAV | Reading audio | BSD 3-Clause. The Windows package includes FFmpeg (LGPL), x264 and x265 (GPL), among others |
| NVIDIA cuBLAS, cuDNN, NVRTC | Computing on the GPU (Windows) | NVIDIA license agreements. Not open source |
| pywebview, FastAPI, Uvicorn, HTTPX, MCP Python SDK, Pydantic, jsonschema | Window, page, communication | MIT or BSD 3-Clause |

The other parts are listed in `uv.lock`. For many of them, the license text is in the folders in `.venv\Lib\site-packages` whose names end in `.dist-info`.

When UnCheval is distributed, the parts are not included either. They are downloaded from their official distributors at the first start.

If you pass on the folder together with `.venv`, you are redistributing the parts. First check the terms of the NVIDIA parts and of FFmpeg, x264 and x265 in PyAV.
