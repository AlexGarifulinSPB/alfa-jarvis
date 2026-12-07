# Alfa Jarvis — Full-Duplex AI Voice Orchestrator

[![Website](https://img.shields.io/badge/Website-gruppa--alfa.tech%2Fjarvis-D4AA5A?style=flat-square)](https://gruppa-alfa.tech/jarvis/)
[![Stack](https://img.shields.io/badge/Stack-Python%20FastAPI%20%7C%20.NET%209%20WPF%20WinMM%20%7C%20WebSocket-28B47E?style=flat-square)](https://gruppa-alfa.tech/jarvis/)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

**Alfa Jarvis** is a low-latency, full-duplex AI voice orchestrator and session wake engine designed to supervise autonomous coding sessions, inbox alerts, and daily briefings hands-free from Windows desktops, iOS Safari, AirPods, and CarPlay.

## Highlights

- **Sub-2ms Hardware Barge-In (Windows):** Native `.NET 9 WPF` desktop client (`windows-client/`) using `winmm.dll` (`16 kHz` capture / `24 kHz` PCM playback) with immediate hardware buffer reset when the user interrupts.
- **Mobile & CarPlay Web Interface:** Full-duplex WebSocket audio streaming with automatic timezone quiet hours and P0 incident breakthrough.
- **Security-First Architecture:** Strict `Origin` and `SameSite=Strict` protection, rate-limited auth, isolated `<untrusted_email>` sandboxing, and mandatory confirmation gates before external actions.

## Quick Start

```bash
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -e ".[dev]"
pytest -v
```

Product page: https://gruppa-alfa.tech/jarvis/
