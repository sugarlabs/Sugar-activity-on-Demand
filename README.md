<p align="center">
  <img src="docs/banner.png" alt="Sugar Activity Studio — generate real Sugar learning activities from a plain-language idea" width="100%">
</p>

<h1 align="center">Sugar Activity Studio</h1>

<p align="center">
  <strong>Turn a plain-language learning idea into a real, installable Sugar activity.</strong>
</p>

<p align="center">
  <img alt="License: GPL-3.0-or-later" src="https://img.shields.io/badge/license-GPL--3.0--or--later-8957e5?style=flat-square">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-3776ab?style=flat-square">
  <img alt="GTK 3" src="https://img.shields.io/badge/UI-GTK%203-4a86cf?style=flat-square">
  <img alt="Platform: Linux" src="https://img.shields.io/badge/platform-linux-f4a63a?style=flat-square">
</p>

<p align="center">
  <a href="https://github.com/sugarlabs/Sugar-activity-on-Demand/releases/latest/download/Sugar_Activity_Studio-x86_64.AppImage">
    <img alt="Download the latest AppImage" src="https://img.shields.io/badge/%E2%AC%87%20Download-latest%20AppImage-e8663f?style=for-the-badge">
  </a>
  &nbsp;
  <a href="https://github.com/sugarlabs/Sugar-activity-on-Demand/releases/latest">
    <img alt="All releases" src="https://img.shields.io/badge/All%20releases-24292f?style=for-the-badge">
  </a>
</p>

<p align="center">
  <sub>One clickable file — GTK, PyGObject, and the Sugar toolkit bundled in. Works on a modern x86_64 Linux desktop with nothing installed. See <a href="#portable-appimage-one-clickable-file">Portable AppImage</a>.</sub>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#requirements">Requirements</a> ·
  <a href="#setup--run">Setup</a> ·
  <a href="#using-the-studio">Usage</a> ·
  <a href="#development">Development</a>
</p>

---

## Overview

**Sugar Activity Studio** is a standalone desktop application for **Activity on Demand** by **Sugar Labs**.

It helps learners and teachers describe an activity in plain words and turn that idea into a complete [Sugar](https://sugarlabs.org) activity. The studio plans, generates, validates, previews, refines, and packages the activity as an installable `.xo` bundle.

Example:

> “A fraction matching game with levels and instant feedback.”

The studio runs on any Linux desktop and does **not** require the Sugar shell to be installed or running. When Sugar *is* installed, the studio is itself a Sugar activity, so it can be launched from the activity ring like any other activity — see [Run from the Sugar activity ring](#run-from-the-sugar-activity-ring).

<p align="center">
  <sub><strong>idea</strong> → enhance → plan → generate → validate → run → preview → refine → export</sub>
</p>

---

## Features

### Sugar-style home

The studio opens with a Sugar-inspired home view centered around your XO identity. Generated activities are arranged around it using the same ring-style geometry as the Sugar shell.

You can open an activity, continue modifying it, or create a new one from the home screen.

### Plain-language creation

Choose a learning area, describe your idea, and send it to the studio.

The prompt enhancement flow can expand short or rough ideas into a clearer activity brief. The enhanced brief is shown back to you, helping you understand what the model will build and how to write stronger prompts.

### Grounded generation

The generation pipeline retrieves patterns from real installed Sugar activities using local RAG. It uses those patterns to plan and generate the activity while staying close to Sugar conventions.

No activity data is uploaded for training.

### Runtime validation

Generated code is not accepted only because it looks correct. Each candidate is validated for syntax, Sugar API usage, import safety, and request alignment.

When GTK runtime infrastructure is available, the activity is run in a separate, minimal-environment subprocess, event-pumped, saved, restored, and checked before it is accepted; otherwise the plan explicitly records that runtime verification remains unavailable. The complete file is generated only once. Failures enter a transactional debugging loop that applies focused SEARCH/REPLACE repairs to that same source, rolls back bad patches, and re-runs every acceptance gate. It never discards a failed candidate for full regeneration.

### Live preview and refinement

Generated activities run directly inside the studio preview.

You can click part of the preview and describe a change. Refinements are applied as minimal patches, with full version history preserved.

### Review and version history

The studio lets you inspect the generated code, review the plan, and move between revisions. This makes the process transparent and easier to debug.

### Export and install

Activities can be exported as `.xo` bundles, exported as buildable Flatpak sources, or installed directly to `~/Activities`.

Installed activities can be launched immediately using `sugar-activity3`.

### Safe by design

Generated code is checked against an import and call allowlist. Network access and unsafe filesystem APIs are blocked, and failure paths are designed to degrade gracefully.

---

## Requirements

The GTK and Sugar dependencies come from your Linux distribution, not PyPI.

| Requirement          | Purpose                                                        |
| -------------------- | -------------------------------------------------------------- |
| Python 3.8 or newer  | Runs the studio                                                |
| GTK 3 + PyGObject    | Provides the desktop UI                                        |
| Sugar Toolkit GTK3   | Sugar widgets, `.xo` packaging, and `sugar-activity3` launcher |
| sugar-artwork themes | Optional Sugar visual styling                                  |

On Debian or Ubuntu:

```sh
sudo apt install python3-gi gir1.2-gtk-3.0 python3-sugar3 sugar-toolkit-gtk3
```

> The studio depends on the Sugar toolkit as a library, the same way a GTK app depends on GTK. It does not require the Sugar desktop shell.

---

## Setup & run

```sh
git clone https://github.com/Ashutoshx7/Sugar-activity-on-Demand.git
cd Sugar-activity-on-Demand
python3 bin/sugar-aod-studio
```

Or run:

```sh
python3 main.py
```

Optionally, install the launcher for your user — `sugar-aod-studio`
then works from any directory and the studio appears in your app menu:

```sh
./install.sh              # ./install.sh --uninstall to remove
sugar-aod-studio
```

The app keeps running from the checkout (`git pull` is the upgrade
path); `pip install` is intentionally not supported because the GTK
and Sugar toolkit dependencies come from your distribution, not PyPI.

### Run from the Sugar activity ring

The studio is also a Sugar activity, so it can be launched from the
activity ring like any other activity — no terminal needed:

```sh
./install.sh --ring        # ./install.sh --uninstall to remove
```

This runs `python3 setup.py dev`, which symlinks this checkout into
`~/Activities/SugarActivityStudio.activity`. Open the Sugar shell and
**Sugar Activity Studio** appears in the ring; the shell launches it via
`sugar-activity3 activity.StudioActivity`. To build a distributable
bundle instead, run `python3 setup.py dist_xo` (produces
`dist/SugarActivityStudio-1.xo`).

> Note: activities you generate from inside the studio still open in a
> separate `sugar-activity3` window rather than as fully ring-integrated
> activities — that integration is planned separately.

### Portable AppImage (one clickable file)

To get a single file you can double-click to launch the studio — with
GTK, PyGObject, and the Sugar toolkit all bundled, so nothing needs to be
installed on the target machine — build an AppImage:

```sh
./packaging/appimage/build-appimage.sh
```

It produces `dist/Sugar_Activity_Studio-x86_64.AppImage` (~54 MB). Mark it
executable and double-click, or run it directly:

```sh
chmod +x dist/Sugar_Activity_Studio-x86_64.AppImage
./dist/Sugar_Activity_Studio-x86_64.AppImage
```

The build downloads `linuxdeploy`, its GTK plugin, and `appimagetool` on
first run (cached under `packaging/appimage/tools/`).

> Caveats: the AppImage is built against the host's glibc, so it runs on
> **modern** desktops (roughly Ubuntu 24.04 / Debian 13 and newer); for
> older distributions, build it inside an older base image. Double-click
> needs FUSE — otherwise run with `--appimage-extract-and-run`.

---

## Connect an AI model

Open the create page and use the provider selector next to the prompt box.

Choose a provider, paste your API key, and save. Keys are stored locally in your profile and are only used to call the provider you select.

To use a model on your own computer or network, choose **Ollama** or **Local server**, enter the server address (for example `http://localhost:11434`) and the model name, then press **Save and test**. No API key is needed. *Local server* works with any OpenAI-compatible server, such as LM Studio, llama.cpp, or LocalAI.

To use Sugar Labs' own [Sugar-AI](https://github.com/sugarlabs/sugar-ai) service, choose **Sugar-AI** and paste a key from <https://ai.sugarlabs.org>. The server picks the model, limits each answer to 8192 tokens, and allows a limited number of requests per day.

| Option       | Details                                                                                |
| ------------ | -------------------------------------------------------------------------------------- |
| Providers    | OpenRouter, Gemini, OpenAI, Claude, DeepSeek, Qwen, Moonshot, Sugar-AI, Ollama, Local server |
| Default      | OpenRouter with `google/gemini-3.5-flash`                                              |
| Offline mode | Keyless local template mode for trying the flow without an AI provider                 |
| Overrides    | `AOD_OPENROUTER_MODEL`, `AOD_GEMINI_MODEL`, `AOD_OLLAMA_MODEL`, `AOD_OLLAMA_NUM_CTX`, and `AOD_LLM_PROVIDER` |

---

## Using the studio

### 1. Home

View all activities you have created around your XO icon. Open an activity, modify an existing one, or create a new project.

### 2. Create

Pick a learning area and describe your idea. Use prompt enhancement to turn a rough idea into a more complete activity brief, or send the prompt directly.

Short prompts can be enhanced automatically using the auto-enhance toggle.

### 3. Studio

Watch the generation pipeline progress, then explore the generated activity through the preview, review, and version tabs.

You can refine the activity by selecting part of the preview or sending a follow-up instruction.

### 4. Ship

Export the activity as an `.xo` bundle, export Flatpak sources, or install it directly to `~/Activities`.

---

## Where things live

| Path                                          | Contents                                                        |
| --------------------------------------------- | --------------------------------------------------------------- |
| `~/.sugar/default/aod/`                       | Projects, sessions, jobs, and locally stored API keys           |
| `~/Activities/`                               | Installed Sugar activities you generate                         |
| `~/Activities/SugarActivityStudio.activity`   | The studio itself, once registered in the ring (`./install.sh --ring`) — a symlink back to this checkout |

The `~/.sugar/default/aod/` directory is shared with a Sugar shell install when one is available.

---

## Development

Run the test suite:

```sh
python3 -m pytest tests/ -q
```

Run linting:

```sh
python3 -m flake8 core llm generation service exports preview ui main.py
```

The codebase is organized by domain:

| Directory     | Purpose                                                    |
| ------------- | ---------------------------------------------------------- |
| `core/`       | Specs, licenses, and project models                        |
| `llm/`        | Providers, credentials, and prompt enhancement             |
| `generation/` | Pipeline, RAG, code generation, repair, validation, and refinement |
| `service/`    | Job queue and sessions                                     |
| `exports/`    | Flatpak and export logic                                   |
| `preview/`    | Activity preview runtime                                   |
| `ui/`         | GTK interface                                              |
| `activity.py`, `activity/`, `setup.py` | Sugar activity bundle: the `StudioActivity` entry class, `activity.info`, icon, and the bundlebuilder script |

The studio has two entry points that share the same `CreateAIActivityPanel` UI: `main.py` (standalone desktop window, via `bin/sugar-aod-studio`) and `activity.py` (`StudioActivity`, launched by `sugar-activity3` from the ring). Both depend only on the Sugar *toolkit* — never the shell (`jarabe`); `tests/test_studio.py` and `tests/test_activity_bundle.py` enforce that.

The complete contributor documentation is available in the Fumadocs site
under [`website/`](website/README.md). Start it with:

```sh
cd website
npm install
npm run dev
```

Then open <http://localhost:3000/docs>. The source pages cover setup, the user
workflow, architecture, generation and repair, providers, persistence,
security, exports, testing, troubleshooting, and contribution conventions.
The earlier concise architecture map remains at
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

A test ensures that no `jarabe` module from the Sugar shell is imported, keeping the studio independent from the full Sugar desktop environment.

---

## Provenance

Sugar Activity Studio was extracted from the `aod-activity-on-demand` branch of the [Sugar shell fork](https://github.com/Ashutoshx7/sugar), where the same experience also runs embedded inside the Sugar home view.

The home ring layout is ported from Sugar's `favoriteslayout.py`.

---

<p align="center">
  <sub>GPL-3.0-or-later, same as Sugar. See <a href="LICENSE">LICENSE</a>.</sub>
</p>
