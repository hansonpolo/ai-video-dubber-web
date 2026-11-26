# Third-party references and notices

This project's pipeline, alignment module, Web UI and adapters were implemented independently. The upstream projects below were consulted during development for design context only; no substantial source file was copied into this repository, and this repository does not redistribute their source snapshots.

| Project | Upstream commit | License | Use here |
|---|---|---|---|
| VideoLingo | `d2d5a046d97526ae4950294cc5663ad520b22f52` | Apache-2.0 | Ideas for word timestamps, semantic splitting, context translation and dubbing stages |
| pyvideotrans | `1fcf1914b38f93589aeae3df78f0cc1379b7093` | GPL-3.0 | High-level ideas for measured duration control, gap use, mixing and subtitle rendering; no code copied |
| F5-TTS | `600e5fdfbf319f84735557aca80a7aaf60d487e6` | MIT | Optional adapter interface reference for zero-shot cloning |
| CosyVoice | `074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc` | Apache-2.0 | Reviewed as an alternative local cloning backend; not integrated in this release |

Because pyvideotrans is GPL-3.0, copying its implementation into a distributable project would create copyleft obligations. This repository deliberately uses an original deterministic gap-flow allocator rather than copying its `_rate.py` implementation.

Runtime dependencies retain their own licenses. FFmpeg, libass, Rubber Band, Noto CJK fonts, faster-whisper, Demucs, pyannote.audio, F5-TTS, FastAPI, NumPy and other optional components are not vendored here. Consult their distributions and model cards before commercial use; some model weights and speaker-diarization models have separate access conditions.

The optional `edge` extra depends on the `edge-tts` package (installed from PyPI, version 7.3.1 at the time of writing; its package metadata declares LGPLv3). It is consumed as an unmodified external dependency, so this project stays under Apache-2.0. The package is a client for Microsoft's online Edge speech service: availability, voice catalogue and service terms are controlled by that service, not by this project. Edge TTS is a standard neural voice, not voice cloning, and it requires network access.

Sample videos and generated media used during development are not included in this repository and are not relicensed by this project.
