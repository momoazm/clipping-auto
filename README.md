# clipping-auto

An automated pipeline that turns long-form source videos into vertical short-form clips end to end — sourcing, moment selection, reframing, captions and publishing — with no manual editing step.

## How it works

1. **Source** — candidate videos are picked from a priority-ordered channel list in [`config/channels.json`](config/channels.json) (`tools/find_source_video.py`) and downloaded with `yt-dlp` (`tools/download_video.py`), skipping anything already in the clipped-history ledger so nothing posts twice.
2. **Transcribe** — speech is transcribed through the Groq Whisper API (`tools/transcribe_video.py`); the pipeline is API-first by design, with no local speech or vision models to install.
3. **Select** — the best moments are chosen from the transcript (`tools/select_clips.py`, `tools/rank_visual_clips.py`), then checked against source storyboards before rendering: high-confidence physical actions get a fixed subject lock, while uncertain speaker/reaction clips keep the safer speaker or wide framing.
4. **Reframe & render** — clips are reframed to vertical 9:16 with a motion-aware crop that follows the action instead of defaulting to blurred letterbox (`tools/reframe_crop.py`, `tools/render_clip.py`), assembled with `ffmpeg` and OpenCV.
5. **Captions & polish** — burned-in captions in configurable styles (`config/caption_styles.json`, `tools/build_captions.py`), plus generated hashtags, music and sound effects (`tools/generate_hashtags.py`, `tools/build_music.py`, `tools/build_sfx.py`).
6. **Publish** — scheduled GitHub Actions workflows upload the finished clips to YouTube and Instagram (`tools/upload_youtube.py`, `tools/upload_instagram.py`) and record state/ledgers back to the repo, so every run is auditable.

Two guards keep a run honest: each publishing run must select at least two distinct clips (`min_clips_per_run` in `config/channels.json`) — a single-clip result fails the source attempt instead of silently uploading one Short — and every selected clip is checked for its required YouTube + Instagram delivery. Caption styles are also A/B tested automatically: one clip per week tries a rotated style, and the experiment is scored against recent posts before anything is adopted.

## Tech stack

Python, `ffmpeg`, `yt-dlp`, OpenCV, Groq Whisper API for transcription, Google APIs for YouTube upload, GitHub Actions for scheduling. Dependencies are in [`requirements.txt`](requirements.txt); `ffmpeg` is a system binary, not a pip package.

## Running it

The pipeline is designed to run unattended in GitHub Actions; all credentials are provided as Actions secrets and reconstructed at runtime — no keys or tokens are committed (see `.gitignore`). Locally:

```bash
git clone https://github.com/momoazm/clipping-auto.git
cd clipping-auto
pip install -r requirements.txt
python tools/daily_tests.py   # offline sanity checks
```

Operational rules and format notes live in [`AGENTS.md`](AGENTS.md).

## Project structure

```
run_daily.py   Daily orchestrator entry point
tools/         Pipeline stages: sourcing, selection, render, upload
config/        Channel, caption-style and experiment configuration
brand/         Fonts, logo and theme
state/         Run ledgers and clipped history (committed by CI)
tests/         Offline tests for pipeline helpers
.github/       Scheduled publishing workflows
```

## Status

Active — running on a daily schedule, publishing to YouTube [@itsmomoclips](https://www.youtube.com/@itsmomoclips) and Instagram [@mrbeasteg](https://www.instagram.com/mrbeasteg). Companion pipeline: [ranking-shorts](https://github.com/momoazm/ranking-shorts).
