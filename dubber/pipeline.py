from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from dubber.adapters.base import ASRResult, DiarizationResult
from dubber.alignment import (
    AlignmentInputError,
    AlignmentItem,
    AlignmentPlan,
    plan_alignment,
)
from dubber.audio import build_vocal_track
from dubber.errors import AdapterError, AlignmentError, DubberError, JobCancelled, JobStateError
from dubber.jobs import JobContext, utc_now
from dubber.media import (
    analyze_background,
    check_disk_space,
    detect_silences,
    extract_audio,
    measure_audio,
    mix_audio,
    mux_soft_subtitles,
    probe_media,
    render_burned_video,
    render_tempo,
    subtitle_language_code,
    validate_full_decode,
)
from dubber.models import Line, TranslationItem, TranslationResult, TTSRequest
from dubber.references import audit_references, select_and_extract_references
from dubber.reporting import write_report
from dubber.segmentation import normalize_segments
from dubber.stages import STAGE_INDEX, STAGE_NAMES, first_incomplete_stage
from dubber.storage import read_json, resolve_within
from dubber.subtitles import generate_subtitles


class VideoPipeline:
    def __init__(self, context: JobContext, registry: Any):
        self.ctx = context
        self.registry = registry
        self.settings = context.manager.settings
        self.options = context.options
        self.root = context.root
        self.lines: list[Line] = []
        self.vocals_path: Path | None = None
        self.no_vocals_path: Path | None = None
        self.separation_info: dict[str, Any] = {}
        self.timeline_data: dict[str, Any] = {}
        self.start_stage = self._determine_start_stage()
        revision = self.ctx.record.get("revision") or {}
        self.revision_seq = int(revision.get("revision_seq", 0) or 0)
        self.retranslate_ids = set(revision.get("retranslate_ids", []) or [])
        self.force_tts_ids = set(revision.get("force_tts_ids", []) or [])
        self._tts_cache: dict[str, Any] = {}
        self._tts_clone_warning_emitted = False
        self._tts_fallback_warning_emitted = False

    def _determine_start_stage(self) -> str:
        record = self.ctx.record
        stage = record.get("stage")
        if stage in STAGE_INDEX and stage != "probe":
            return stage
        return first_incomplete_stage(record)

    def run(self) -> None:
        self._prepare_state()
        start_index = STAGE_INDEX[self.start_stage]
        for stage in STAGE_NAMES[start_index:]:
            if stage == "probe":
                continue
            self._check_cancelled()
            check_disk_space(self.settings.data_dir, self.settings.server.min_free_disk_mb)
            self.ctx.progress(stage, 0.0)
            self.ctx.log(f"Stage started: {stage}", stage=stage)
            handler = getattr(self, f"_stage_{stage}")
            data = handler() or {}
            self._check_cancelled()
            self.ctx.checkpoint(stage, data)
            self.ctx.progress(stage, 1.0)
            self.ctx.log(f"Stage completed: {stage}", stage=stage)

    def _check_cancelled(self) -> None:
        record = self.ctx.record
        if record.get("cancel_requested"):
            raise JobCancelled(
                "Cancellation requested by user; completed checkpoints are preserved",
                stage=record.get("stage") or self.start_stage,
            )

    def _revision_suffix(self) -> str:
        return f"_rev{self.revision_seq:02d}" if self.revision_seq else ""

    def _prepare_state(self) -> None:
        index = STAGE_INDEX[self.start_stage]
        if index <= STAGE_INDEX["asr"]:
            self.lines = []
        elif index <= STAGE_INDEX["translate"]:
            self.lines = self._load_lines("segments.json", required=True)
        elif index == STAGE_INDEX["tts"]:
            self.lines = self._load_lines("segments.json", required=True)
            self._apply_translations_file(required=True)
            if self.ctx.record.get("revision_pending"):
                for line in self.lines:
                    if line.id in self.force_tts_ids:
                        line.retries = 0
                self.ctx.update(revision_pending=False)
            elif self.ctx.record.get("manual_edit_pending"):
                for line in self.lines:
                    line.retries = 0
                self.ctx.update(manual_edit_pending=False)
        elif index == STAGE_INDEX["align"]:
            if (self.root / "tts.json").is_file():
                self.lines = self._load_lines("tts.json", required=True)
            else:
                self.lines = self._load_lines("timeline.json", required=True)
        else:
            self.lines = self._load_lines("timeline.json", required=True)
            self.timeline_data = self.ctx.read_json("timeline.json", {}) or {}

        if index > STAGE_INDEX["separate"] and index <= STAGE_INDEX["align"]:
            if (self.root / "separation.json").is_file():
                self._load_separation()

    def _load_lines(self, filename: str, *, required: bool = False) -> list[Line]:
        path = self.root / filename
        if not path.is_file():
            if required:
                stage = self.start_stage
                raise JobStateError(
                    f"Required checkpoint file {filename} is missing; resume from an earlier stage "
                    f"instead of {stage}"
                )
            return []
        data = read_json(path, {})
        raw = data.get("segments", []) if isinstance(data, dict) else data
        if not isinstance(raw, list):
            raise JobStateError(f"{filename} does not contain a segments list")
        return [Line.model_validate(entry) for entry in raw if isinstance(entry, dict)]

    def _save_lines(self, filename: str, lines: list[Line], **extra: Any) -> None:
        data = {
            "schema_version": 1,
            "updated_at": utc_now(),
            "segments": [line.model_dump(mode="json") for line in lines],
        }
        data.update(extra)
        self.ctx.save_json(filename, data)

    def _load_separation(self) -> None:
        data = self.ctx.read_json("separation.json", {})
        if not data:
            raise JobStateError("separation.json is missing; resume from the separate stage")
        self.separation_info = data
        vocals = data.get("vocals_path")
        no_vocals = data.get("no_vocals_path")
        if not vocals or not no_vocals:
            raise JobStateError("separation.json does not contain vocals/no_vocals paths")
        self.vocals_path = self.ctx.path(vocals)
        self.no_vocals_path = self.ctx.path(no_vocals)
        if not self.vocals_path.is_file() or not self.no_vocals_path.is_file():
            raise JobStateError("Separated audio is missing; resume from the separate stage")

    def _ensure_separation(self) -> None:
        if self.vocals_path is None or self.no_vocals_path is None:
            self._load_separation()

    def _stage_extract(self) -> dict[str, Any]:
        source = self.ctx.manager.artifact_path(self.ctx.job_id, "source").path
        output = self.root / "source.wav"
        self.ctx.log("Extracting the first audio track to 44.1 kHz stereo PCM")
        extract_audio(source, output)
        return {"audio": "source.wav", "sample_rate": 44100, "channels": 2}

    def _stage_separate(self) -> dict[str, Any]:
        adapter = self.registry.separation(
            self.options.separation_provider,
            allow_degraded=self.options.allow_degraded_audio,
        )
        self.ctx.log(f"Running vocal separation adapter: {self.options.separation_provider}")
        work_dir = self.root / "separated"
        work_dir.mkdir(parents=True, exist_ok=True)
        result = adapter.separate(self.root / "source.wav", work_dir)

        vocals_absolute = Path(result.vocals_path)
        no_vocals_absolute = Path(result.no_vocals_path)
        if not vocals_absolute.is_absolute():
            vocals_absolute = work_dir / vocals_absolute
        if not no_vocals_absolute.is_absolute():
            no_vocals_absolute = work_dir / no_vocals_absolute
        self.vocals_path = resolve_within(self.root, vocals_absolute)
        self.no_vocals_path = resolve_within(self.root, no_vocals_absolute)
        if not self.vocals_path.is_file() or not self.no_vocals_path.is_file():
            raise DubberError("Separation adapter returned missing audio files", stage="separate")

        vocals_relative = self.vocals_path.relative_to(self.root).as_posix()
        no_vocals_relative = self.no_vocals_path.relative_to(self.root).as_posix()
        self.separation_info = {
            "provider": result.provider,
            "model": result.model,
            "is_mock": result.is_mock,
            "degraded": result.degraded,
            "warnings": result.warnings,
            "metadata": result.metadata,
            "vocals_path": vocals_relative,
            "no_vocals_path": no_vocals_relative,
            "created_at": utc_now(),
        }
        self.ctx.save_json("separation.json", self.separation_info)
        self.ctx.adapter(
            "separation",
            {
                "provider": result.provider,
                "model": result.model,
                "is_mock": result.is_mock,
                "degraded": result.degraded,
                **result.metadata,
            },
        )
        for warning in result.warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="separate")
        return {
            "provider": result.provider,
            "vocals_path": vocals_relative,
            "no_vocals_path": no_vocals_relative,
            "degraded": result.degraded,
            "is_mock": result.is_mock,
        }

    def _stage_asr(self) -> dict[str, Any]:
        self._ensure_separation()
        assert self.vocals_path is not None
        asr_adapter = self.registry.asr(self.options.asr_provider)
        self.ctx.log(f"Running ASR adapter: {self.options.asr_provider}")
        asr_result: ASRResult = asr_adapter.transcribe(
            self.vocals_path,
            self.options.source_language,
            float(self.ctx.record["media"]["duration"]),
        )
        asr_metadata = {
            "provider": asr_adapter.provider,
            "is_mock": asr_adapter.is_mock,
            **asr_result.metadata,
        }
        self.ctx.adapter("asr", asr_metadata)
        for warning in asr_result.warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="asr")
        self.ctx.progress("asr", 0.55)

        diarization_provider = self.options.diarization_provider
        try:
            diarization_adapter = self.registry.diarization(diarization_provider)
            diarization_result: DiarizationResult = diarization_adapter.assign_speakers(
                asr_result.lines, self.vocals_path
            )
        except AdapterError as exc:
            if diarization_provider != "pyannote":
                raise
            warning = (
                f"pyannote diarization unavailable ({exc.message}); falling back to the explicit "
                "single-speaker mode. Speaker-specific cloning is therefore degraded."
            )
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="asr", details=exc.details)
            diarization_adapter = self.registry.diarization("single")
            diarization_result = diarization_adapter.assign_speakers(asr_result.lines, self.vocals_path)
            diarization_result.metadata["fallback_from"] = "pyannote"
            diarization_result.warnings.append(warning)

        diarization_metadata = {
            "provider": diarization_adapter.provider,
            "is_mock": diarization_adapter.is_mock,
            **diarization_result.metadata,
        }
        self.ctx.adapter("diarization", diarization_metadata)
        for warning in diarization_result.warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="asr")

        normalized = normalize_segments(
            diarization_result.lines,
            self.settings.pipeline,
            language=self.options.source_language,
            media_duration=float(self.ctx.record["media"]["duration"]),
        )
        self.lines = normalized.lines
        for warning in normalized.warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="asr")
        self._save_lines(
            "segments.json",
            self.lines,
            asr=asr_metadata,
            diarization=diarization_metadata,
            segmentation_warnings=normalized.warnings,
        )
        self.ctx.log(f"ASR and segmentation produced {len(self.lines)} usable lines")
        return {
            "segment_count": len(self.lines),
            "asr": asr_metadata,
            "diarization": diarization_metadata,
        }

    def _stage_references(self) -> dict[str, Any]:
        if not self.lines:
            self.ctx.save_json(
                "references.json",
                {"schema_version": 1, "references": [], "clone_enabled": self.options.clone_voice},
            )
            return {"reference_count": 0}
        if not self.options.clone_voice:
            for line in self.lines:
                line.reference_audio = None
                line.reference_text = None
            self.ctx.save_json(
                "references.json",
                {
                    "schema_version": 1,
                    "references": [],
                    "clone_enabled": False,
                    "notice": "Voice cloning disabled by user; ordinary TTS voice will be used.",
                },
            )
            self._save_lines("segments.json", self.lines)
            self.ctx.log("Voice cloning disabled; skipping speaker reference extraction")
            return {"reference_count": 0, "clone_enabled": False}

        self._ensure_separation()
        assert self.vocals_path is not None
        self.lines, references, warnings = select_and_extract_references(
            self.lines,
            self.vocals_path,
            self.root,
        )
        reference_audit = audit_references(self.lines)
        if not reference_audit["valid"]:
            warnings.extend(reference_audit["errors"])
        for warning in warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="references")
        self.ctx.save_json(
            "references.json",
            {
                "schema_version": 1,
                "clone_enabled": True,
                "selection_method": "duration/confidence/no-speaker-overlap heuristic",
                "references": [reference.model_dump(mode="json") for reference in references],
                "warnings": warnings,
                "audit": reference_audit,
            },
        )
        self._save_lines("segments.json", self.lines)
        self.ctx.adapter(
            "reference_selector",
            {
                "provider": "clean-speaker-heuristic",
                "model": "duration-confidence-overlap-v1",
                "reference_count": len(references),
                "is_mock": False,
            },
        )
        self.ctx.log(f"Extracted {len(references)} speaker reference clip(s)")
        return {"reference_count": len(references), "clone_enabled": True}

    def _translation_items(self, *, shorten_ids: set[str] | None = None) -> list[TranslationItem]:
        shorten_ids = shorten_ids or set()
        items: list[TranslationItem] = []
        for index, line in enumerate(self.lines):
            before = " | ".join(item.source_text for item in self.lines[max(0, index - 2) : index])
            after = " | ".join(item.source_text for item in self.lines[index + 1 : index + 3])
            items.append(
                TranslationItem(
                    id=line.id,
                    source_text=line.source_text,
                    start=line.start,
                    end=line.end,
                    speaker_id=line.speaker_id,
                    before_text=before,
                    after_text=after,
                    current_translation=line.translation,
                    max_raw_duration=max(0.3, (line.end - line.start) * self.options.max_tempo),
                    shorten=line.id in shorten_ids,
                )
            )
        return items

    def _stage_translate(self) -> dict[str, Any]:
        if not self.lines:
            self._save_translations([])
            return {"translated": 0}
        translator = self.registry.translator(self.options.translation_provider)
        self.ctx.log(f"Translating {len(self.lines)} lines with {self.options.translation_provider}")
        results = translator.translate_batch(
            self._translation_items(),
            source_language=self.options.source_language,
            target_language=self.options.target_language,
        )
        result_map = {result.id: result for result in results}
        expected = {line.id for line in self.lines}
        if set(result_map) != expected:
            raise AdapterError("Translation adapter returned mismatched segment IDs", stage="translate")
        for line in self.lines:
            result = result_map[line.id]
            self._apply_translation_result(line, result)
            line.status = "translated"
        self._save_translations(self.lines)
        metadata = self._translation_metadata(results)
        warnings = metadata.pop("_warnings", [])
        self.ctx.adapter("translation", metadata)
        for warning in warnings:
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="translate")
        return {"translated": len(results), **metadata}

    def _apply_translation_result(self, line: Line, result: TranslationResult) -> None:
        line.translation = result.text
        line.translation_provider = result.provider
        line.translation_model = result.model
        line.translation_is_mock = result.is_mock
        line.translation_format_retries = result.retries
        for warning in result.warnings:
            if warning not in line.warnings:
                line.warnings.append(warning)

    @staticmethod
    def _translation_metadata(results: list[TranslationResult]) -> dict[str, Any]:
        providers = sorted({result.provider for result in results})
        models = sorted({result.model for result in results})
        warnings = list(dict.fromkeys(warning for result in results for warning in result.warnings))
        return {
            "provider": providers[0] if len(providers) == 1 else "mixed",
            "providers": providers,
            "model": models[0] if len(models) == 1 else ", ".join(models),
            "models": models,
            "is_mock": any(result.is_mock for result in results),
            "line_count": len(results),
            "format_retries": sum(result.retries for result in results),
            "_warnings": warnings,
        }

    def _save_translations(self, lines: list[Line]) -> None:
        self.ctx.save_json(
            "translations.json",
            {
                "schema_version": 1,
                "target_language": self.options.target_language,
                "updated_at": utc_now(),
                "segments": [
                    {
                        "id": line.id,
                        "source_text": line.source_text,
                        "translation": line.translation,
                        "start": line.start,
                        "end": line.end,
                        "speaker_id": line.speaker_id,
                    }
                    for line in lines
                ],
            },
        )

    def _apply_translations_file(self, *, required: bool) -> None:
        path = self.root / "translations.json"
        if not path.is_file():
            if required:
                raise JobStateError("translations.json is missing; resume from the translate stage")
            return
        data = read_json(path, {})
        entries = data.get("segments", data.get("translations", [])) if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise JobStateError("translations.json must contain a segments list")
        translations = {
            str(entry["id"]): str(entry.get("translation", entry.get("text", "")))
            for entry in entries
            if isinstance(entry, dict) and entry.get("id")
        }
        for line in self.lines:
            if line.id not in translations:
                raise JobStateError(f"translations.json is missing segment {line.id}")
            line.translation = translations[line.id]

    def _load_tts_cache(self) -> dict[str, Any]:
        data = self.ctx.read_json("tts_cache.json", {})
        return data.get("entries", {}) if isinstance(data, dict) else {}

    def _save_tts_cache(self) -> None:
        self.ctx.save_json(
            "tts_cache.json",
            {"schema_version": 1, "updated_at": utc_now(), "entries": self._tts_cache},
        )

    def _cache_key(self, line: Line, adapter: Any) -> str:
        payload = {
            "text": line.translation,
            "provider": self.options.tts_provider,
            "fallback_provider": self.options.tts_fallback_provider,
            "clone": self.options.clone_voice,
            "reference_audio": line.reference_audio,
            "reference_text": line.reference_text,
            "adapter_config": self.settings.adapters.model_dump(mode="json"),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _apply_cached_tts(self, line: Line, entry: dict[str, Any]) -> None:
        line.tts_audio = entry.get("tts_audio")
        line.tts_duration = entry.get("tts_duration")
        line.tts_sample_rate = entry.get("tts_sample_rate")
        line.tts_provider = entry.get("tts_provider")
        line.tts_model = entry.get("tts_model")
        line.tts_is_mock = bool(entry.get("tts_is_mock"))
        line.tts_cloning_used = bool(entry.get("tts_cloning_used"))
        line.tts_metadata = entry.get("tts_metadata", {})
        line.status = "tts_ready"

    def _stage_tts(self) -> dict[str, Any]:
        if self.retranslate_ids:
            translator = self.registry.translator(self.options.translation_provider)
            items = {item.id: item for item in self._translation_items()}
            for line in self.lines:
                if line.id not in self.retranslate_ids:
                    continue
                self._check_cancelled()
                result = translator.translate_batch(
                    [items[line.id]],
                    source_language=self.options.source_language,
                    target_language=self.options.target_language,
                )[0]
                self._apply_translation_result(line, result)
                line.retries = 0
                line.status = "translated"
                self.ctx.log(f"Regenerated translation for {line.id}", stage="tts")
            self._save_translations(self.lines)
        self._tts_cache = self._load_tts_cache()
        adapter = self.registry.tts(self.options.tts_provider)
        cache_hits = 0
        for index, line in enumerate(self.lines):
            self._check_cancelled()
            if not line.translation.strip():
                raise AdapterError(f"Segment {line.id} has an empty translation", stage="tts")
            key = self._cache_key(line, adapter)
            cached = self._tts_cache.get(line.id)
            if (
                line.id not in self.force_tts_ids
                and isinstance(cached, dict)
                and cached.get("cache_key") == key
                and cached.get("tts_audio")
                and (self.root / str(cached["tts_audio"])).is_file()
            ):
                self._apply_cached_tts(line, cached)
                if not self.ctx.record.get("manual_edit_pending") and cached.get("retries") is not None:
                    line.retries = int(cached["retries"])
                cache_hits += 1
            else:
                self._synthesize_one(line, adapter=adapter, cache_key=key)
            self.ctx.progress("tts", (index + 1) / max(1, len(self.lines)))

        self._save_lines("tts.json", self.lines, cache_hits=cache_hits)
        providers = sorted({line.tts_provider or "unknown" for line in self.lines})
        models = sorted({line.tts_model or "unknown" for line in self.lines})
        metadata = {
            "provider": providers[0] if len(providers) == 1 else "mixed",
            "providers": providers,
            "model": models[0] if len(models) == 1 else ", ".join(models),
            "models": models,
            "is_mock": any(line.tts_is_mock for line in self.lines),
            "cloning_used": any(line.tts_cloning_used for line in self.lines),
            "line_count": len(self.lines),
            "cache_hits": cache_hits,
        }
        self.ctx.adapter("tts", metadata)
        if metadata["is_mock"]:
            warning = "MOCK TTS was used for at least one line; audio is a synthetic fixture, not speech."
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="tts")
        return metadata

    def _synthesize_one(
        self, line: Line, *, adapter: Any | None = None, cache_key: str | None = None
    ) -> None:
        primary = adapter or self.registry.tts(self.options.tts_provider)
        use_clone = self.options.clone_voice
        if use_clone and not getattr(primary, "supports_cloning", False):
            if not self._tts_clone_warning_emitted:
                message = (
                    f"TTS provider {primary.provider} does not support voice cloning; using its ordinary "
                    "voice for all lines. Select f5_tts or another cloning adapter to enable cloning."
                )
                self.ctx.warning(message)
                self.ctx.log(message, level="warning", stage="tts")
                self._tts_clone_warning_emitted = True
            use_clone = False

        suffix = self._revision_suffix()
        output_relative = f"tts/{line.id}_r{line.retries}{suffix}.wav"
        output_path = self.ctx.path(output_relative)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        reference_path = None
        if line.reference_audio:
            reference_path = str(self.ctx.path(line.reference_audio))
        request = TTSRequest(
            segment_id=line.id,
            text=line.translation,
            language=self.options.target_language,
            speaker_id=line.speaker_id,
            reference_audio=reference_path,
            reference_text=line.reference_text,
            output_path=str(output_path),
            clone_voice=use_clone,
        )
        try:
            result = primary.synthesize(request)
            provider_used = primary.provider
            fallback_from = None
        except Exception as primary_exc:
            fallback_name = self.options.tts_fallback_provider
            can_fallback = (
                self.options.tts_provider != "mock"
                and fallback_name
                and fallback_name != self.options.tts_provider
            )
            if not can_fallback:
                raise
            if not self._tts_fallback_warning_emitted:
                message = (
                    f"Primary TTS ({self.options.tts_provider}) failed for {line.id}; switching to "
                    f"explicit ordinary-TTS fallback {fallback_name}. Voice cloning was not used for "
                    "the fallback audio."
                )
                self.ctx.warning(message)
                self.ctx.log(
                    message,
                    level="warning",
                    stage="tts",
                    details=getattr(primary_exc, "details", str(primary_exc)),
                )
                self._tts_fallback_warning_emitted = True
            fallback = self.registry.tts(fallback_name)
            fallback_relative = f"tts/{line.id}_r{line.retries}{suffix}_fallback.wav"
            fallback_path = self.ctx.path(fallback_relative)
            request.output_path = str(fallback_path)
            request.clone_voice = False
            try:
                result = fallback.synthesize(request)
            except Exception as fallback_exc:
                raise AdapterError(
                    f"Both primary TTS {primary.provider} and fallback {fallback_name} failed for {line.id}",
                    stage="tts",
                    details=(
                        f"Primary: {getattr(primary_exc, 'message', str(primary_exc))}\n"
                        f"Fallback: {getattr(fallback_exc, 'message', str(fallback_exc))}\n"
                        f"{getattr(fallback_exc, 'details', '')}"
                    )[-7000:],
                ) from fallback_exc
            output_relative = fallback_relative
            output_path = fallback_path
            provider_used = fallback.provider
            fallback_from = primary.provider

        line.tts_audio = output_relative
        line.tts_duration = result.duration
        line.tts_sample_rate = result.sample_rate
        line.tts_provider = result.provider if provider_used == result.provider else provider_used
        line.tts_model = result.model
        line.tts_is_mock = result.is_mock
        line.tts_cloning_used = result.cloning_used
        metadata = dict(result.metadata)
        metadata["fallback_from"] = fallback_from
        metadata["text_hash"] = hashlib.sha256(line.translation.encode("utf-8")).hexdigest()
        line.tts_metadata = metadata
        line.status = "tts_ready"
        line.errors = []
        if result.is_mock and "MOCK TTS" not in " ".join(line.warnings):
            line.warnings.append("MOCK TTS: synthetic marker audio, not speech")
        if fallback_from:
            line.warnings.append(
                f"TTS fallback from {fallback_from} to {line.tts_provider}; cloning not used"
            )

        key = cache_key or self._cache_key(line, primary)
        self._tts_cache[line.id] = {
            "cache_key": key,
            "tts_audio": line.tts_audio,
            "tts_duration": line.tts_duration,
            "tts_sample_rate": line.tts_sample_rate,
            "tts_provider": line.tts_provider,
            "tts_model": line.tts_model,
            "tts_is_mock": line.tts_is_mock,
            "tts_cloning_used": line.tts_cloning_used,
            "tts_metadata": line.tts_metadata,
            "text": line.translation,
            "updated_at": utc_now(),
        }
        self._save_tts_cache()

    def _alignment_items(self) -> list[AlignmentItem]:
        items: list[AlignmentItem] = []
        for line in self.lines:
            if not line.tts_audio:
                raise AlignmentError(f"Missing TTS audio for {line.id}", stage="align")
            audio_path = self.ctx.path(line.tts_audio)
            if not audio_path.is_file():
                raise AlignmentError(
                    f"TTS audio file is missing for {line.id}: {line.tts_audio}", stage="align"
                )
            duration = line.tts_duration
            if not duration or duration <= 0:
                duration, _ = measure_audio(audio_path, stage="align")
                line.tts_duration = duration
            items.append(
                AlignmentItem(
                    id=line.id,
                    start=line.start,
                    end=line.end,
                    raw_duration=float(duration),
                    retries=line.retries,
                )
            )
        return items

    def _silence_intervals(self) -> tuple[list[tuple[float, float]] | None, dict[str, Any]]:
        if self.vocals_path is None and (self.root / "separation.json").is_file():
            try:
                self._load_separation()
            except (DubberError, JobStateError):
                pass
        if self.vocals_path is None:
            warning = (
                "Separated vocals unavailable; gap borrowing disabled because silence cannot be verified."
            )
            self.ctx.warning(warning)
            return [], {"status": "unavailable", "intervals": [], "warning": warning}
        try:
            intervals = detect_silences(
                self.vocals_path,
                noise_db=self.settings.pipeline.silence_noise_db,
                min_duration=self.settings.pipeline.silence_min_duration,
            )
            info = {
                "status": "detected",
                "noise_db": self.settings.pipeline.silence_noise_db,
                "min_duration": self.settings.pipeline.silence_min_duration,
                "intervals": [{"start": start, "end": end} for start, end in intervals],
            }
            self.ctx.save_json("silence.json", info)
            return intervals, info
        except Exception as exc:
            warning = (
                "Silence detection failed; gap borrowing is disabled rather than assuming a gap is silent. "
                f"{getattr(exc, 'message', str(exc))}"
            )
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="align", details=getattr(exc, "details", None))
            return [], {"status": "failed", "intervals": [], "warning": warning}

    def _plan(
        self,
        items: list[AlignmentItem],
        silence_intervals: list[tuple[float, float]] | None,
    ) -> AlignmentPlan:
        try:
            return plan_alignment(
                items,
                video_duration=float(self.ctx.record["media"]["duration"]),
                max_tempo=self.options.max_tempo,
                allow_gap_borrowing=self.options.allow_gap_borrowing,
                max_borrow_before=self.options.max_borrow_before,
                max_borrow_after=self.options.max_borrow_after,
                gap_safety=self.options.gap_safety,
                max_retranslation_retries=self.options.max_retranslation_retries,
                silence_intervals=silence_intervals,
            )
        except AlignmentInputError as exc:
            raise AlignmentError(f"Cannot align timeline: {exc}", stage="align") from exc

    def _retranslate_for_placement(self, line: Line, placement: Any) -> None:
        item = self._translation_items(shorten_ids={line.id})[self.lines.index(line)]
        item.current_translation = line.translation
        item.max_raw_duration = placement.max_raw_duration
        translator = self.registry.translator(self.options.translation_provider)
        try:
            result = translator.translate_batch(
                [item],
                source_language=self.options.source_language,
                target_language=self.options.target_language,
            )[0]
        except AdapterError as exc:
            raise AdapterError(
                f"Duration-retry translation failed for {line.id}: {exc.message}",
                stage="align",
                details=exc.details,
            ) from exc
        if result.id != line.id or not result.text.strip():
            raise AdapterError(f"Retranslation returned an invalid result for {line.id}", stage="align")
        line.retries += 1
        self._apply_translation_result(line, result)
        self._save_translations(self.lines)
        self.ctx.log(
            f"Retranslated {line.id} for duration (retry {line.retries}/"
            f"{self.options.max_retranslation_retries})",
            stage="align",
        )
        try:
            self._synthesize_one(line)
        except AdapterError as exc:
            raise AdapterError(
                f"Duration-retry TTS failed for {line.id}: {exc.message}",
                stage="align",
                details=exc.details,
            ) from exc

    def _apply_placement_to_line(self, line: Line, placement: Any) -> None:
        line.status = "placed"
        line.final_start = placement.final_start
        line.final_end = placement.final_end
        line.tempo = placement.tempo
        line.borrow_before = placement.borrow_before
        line.borrow_after = placement.borrow_after
        line.deficit = placement.deficit
        line.available_output_duration = placement.available_output_duration
        line.max_raw_duration = placement.max_raw_duration
        line.available_start = placement.available_start
        line.available_end = placement.available_end
        line.retries = placement.retries
        line.errors = []
        for warning in placement.warnings:
            if warning not in line.warnings:
                line.warnings.append(warning)

    def _write_timeline(
        self,
        plan: AlignmentPlan,
        *,
        silence_info: dict[str, Any],
        track_info: dict[str, Any] | None,
        skipped_placements: list[dict[str, Any]] | None = None,
    ) -> None:
        data = {
            "schema_version": 1,
            "generated_at": utc_now(),
            "video_duration": float(self.ctx.record["media"]["duration"]),
            "target_language": self.options.target_language,
            "max_tempo": self.options.max_tempo,
            "allow_gap_borrowing": self.options.allow_gap_borrowing,
            "gap_safety": self.options.gap_safety,
            "silence_detection": plan.silence_detection,
            "silence": silence_info,
            "validation": plan.validation,
            "track": track_info,
            "sample_rate": (track_info or {}).get("sample_rate"),
            "revision": {
                "revision_seq": self.revision_seq,
                "retranslate_ids": sorted(self.retranslate_ids),
                "force_tts_ids": sorted(self.force_tts_ids),
            },
            "placements": [placement.to_dict() for placement in plan.placements] + (skipped_placements or []),
            "segments": [line.model_dump(mode="json") for line in self.lines],
        }
        self.timeline_data = data
        self.ctx.save_json("timeline.json", data)
        self.ctx.register_artifact("timeline", "timeline.json")

    def _stage_align(self) -> dict[str, Any]:
        for line in self.lines:
            line.actual_shift_seconds = 0.0
        if not self.lines:
            empty_plan = self._plan([], [])
            track_info = build_vocal_track(
                [], self.root, self.root / "dubbed_vocals.wav", float(self.ctx.record["media"]["duration"])
            )
            self._write_timeline(
                empty_plan,
                silence_info={"status": "no_speech", "intervals": []},
                track_info=track_info,
            )
            return {"aligned": 0, "validation": track_info["validation"]}

        items = self._alignment_items()
        silence_intervals, silence_info = self._silence_intervals()
        skipped_placements: list[dict[str, Any]] = []
        while True:
            self._check_cancelled()
            plan = self._plan(items, silence_intervals)
            if plan.retry_ids:
                for segment_id in plan.retry_ids:
                    placement = plan.by_id()[segment_id]
                    line = next(line for line in self.lines if line.id == segment_id)
                    self._retranslate_for_placement(line, placement)
                    item = next(item for item in items if item.id == segment_id)
                    item.raw_duration = float(
                        line.tts_duration or measure_audio(self.ctx.path(line.tts_audio), stage="align")[0]
                    )
                    item.retries = line.retries
                continue
            if plan.failed_ids and self.options.skip_unfit:
                for segment_id in plan.failed_ids:
                    placement = plan.by_id()[segment_id]
                    line = next(line for line in self.lines if line.id == segment_id)
                    line.status = "skipped"
                    line.final_start = None
                    line.final_end = None
                    line.deficit = placement.deficit
                    line.available_output_duration = placement.available_output_duration
                    line.max_raw_duration = placement.max_raw_duration
                    line.available_start = placement.available_start
                    line.available_end = placement.available_end
                    message = (
                        f"SKIPPED by explicit user policy: insufficient safe timeline capacity "
                        f"(deficit {placement.deficit:.3f}s). No audio was truncated or overlapped."
                    )
                    line.errors.append(message)
                    line.warnings.append(message)
                    skipped_placements.append(placement.to_dict())
                    self.ctx.warning(f"{segment_id}: {message}")
                    self.ctx.log(message, level="warning", stage="align")
                skipped_ids = {entry["id"] for entry in skipped_placements}
                items = [item for item in items if item.id not in skipped_ids]
                continue
            break

        for placement in plan.placements:
            self._check_cancelled()
            line = next(line for line in self.lines if line.id == placement.id)
            if placement.status == "placed":
                self._apply_placement_to_line(line, placement)
            else:
                line.status = "failed"
                line.final_start = None
                line.final_end = None
                line.deficit = placement.deficit
                line.available_output_duration = placement.available_output_duration
                line.max_raw_duration = placement.max_raw_duration
                line.errors.extend(placement.warnings or [f"Alignment failed for {line.id}"])

        if plan.failed_ids:
            plan.validation = {
                **plan.validation,
                "valid": False,
                "failed_count": len(plan.failed_ids),
            }
            self._write_timeline(plan, silence_info=silence_info, track_info=None)
            failed = ", ".join(plan.failed_ids)
            raise AlignmentError(
                f"Could not fit {len(plan.failed_ids)} line(s) without overlap or truncation: {failed}. "
                "Edit translations and resume from TTS, increase max tempo/gap borrowing if safe, "
                "or explicitly enable skip_unfit. See timeline.json/report.json for deficits.",
                stage="align",
            )

        aligned_dir = self.root / "aligned"
        aligned_dir.mkdir(parents=True, exist_ok=True)
        for placement in plan.placements:
            self._check_cancelled()
            if placement.status != "placed":
                continue
            line = next(line for line in self.lines if line.id == placement.id)
            assert line.tts_audio is not None
            input_path = self.ctx.path(line.tts_audio)
            output_relative = f"aligned/{line.id}{self._revision_suffix()}.wav"
            output_path = self.ctx.path(output_relative)
            render_tempo(input_path, output_path, placement.tempo)
            line.processed_audio = output_relative
            line.processed_duration = measure_audio(output_path, stage="align")[0]

        self._write_timeline(
            plan, silence_info=silence_info, track_info=None, skipped_placements=skipped_placements
        )
        try:
            track_info = build_vocal_track(
                self.lines,
                self.root,
                self.root / "dubbed_vocals.wav",
                float(self.ctx.record["media"]["duration"]),
                gap_safety=self.options.gap_safety,
            )
        except Exception as exc:
            plan.validation = {
                "valid": False,
                "error": getattr(exc, "message", str(exc)),
                "overlap_count": None,
            }
            self._write_timeline(
                plan,
                silence_info=silence_info,
                track_info=None,
                skipped_placements=skipped_placements,
            )
            raise

        plan.validation = track_info["validation"]
        plan.validation["actual_audio_measured"] = True
        self._write_timeline(
            plan,
            silence_info=silence_info,
            track_info=track_info,
            skipped_placements=skipped_placements,
        )
        self.ctx.adapter(
            "alignment",
            {
                "provider": "deterministic-gap-flow",
                "model": "tempo-gap-v1",
                "is_mock": False,
                "max_tempo": self.options.max_tempo,
                "gap_borrowing": self.options.allow_gap_borrowing,
                "overlap_count": track_info["validation"]["overlap_count"],
                "sample_rate": track_info["sample_rate"],
            },
        )
        self.ctx.log(
            f"Aligned {len(plan.placements)} line(s); overlap_count="
            f"{track_info['validation']['overlap_count']}, min_gap="
            f"{track_info['validation']['min_gap_seconds']}s"
        )
        return {
            "aligned": len(plan.placements),
            "skipped": len(skipped_placements),
            "validation": track_info["validation"],
            "sample_rate": track_info["sample_rate"],
        }

    def _stage_mix(self) -> dict[str, Any]:
        self._ensure_separation()
        assert self.no_vocals_path is not None
        output = self.root / "mixed_audio.wav"
        self.ctx.log("Mixing English vocals with separated background and applying loudness/limiting")
        mix_audio(
            self.root / "dubbed_vocals.wav",
            self.no_vocals_path,
            output,
            vocals_volume=self.options.vocals_volume,
            bgm_volume=self.options.bgm_volume,
            loudness_target=self.options.loudness_target,
        )
        duration, sample_rate = measure_audio(output, stage="mix")
        media_duration = float(self.ctx.record["media"]["duration"])
        if abs(duration - media_duration) > 0.35:
            warning = f"Mixed audio duration {duration:.3f}s differs from video {media_duration:.3f}s"
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="mix")
        info = {
            "duration": duration,
            "sample_rate": sample_rate,
            "vocals_volume": self.options.vocals_volume,
            "bgm_volume": self.options.bgm_volume,
            "loudness_target": self.options.loudness_target,
            "background_provider": self.separation_info.get("provider"),
            "background_degraded": self.separation_info.get("degraded", False),
        }
        self.ctx.save_json("mix.json", info)
        background = analyze_background(self.no_vocals_path, media_duration)
        self.ctx.save_json("background_analysis.json", background)
        if not background["present"]:
            warning = (
                "Background audio analysis found no meaningful BGM in no_vocals.wav; "
                "this output cannot be claimed to preserve background music."
            )
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="mix")
        if not background["duration_matches"]:
            self.ctx.warning(
                f"BGM duration differs from video by {background['duration_delta_seconds']:.3f}s"
            )
        info["background"] = background
        return info

    def _stage_subtitles(self) -> dict[str, Any]:
        media = self.ctx.record["media"]
        try:
            info = generate_subtitles(
                self.lines,
                self.root,
                self.options,
                width=media.get("width"),
                height=media.get("height"),
            )
        except ValueError as exc:
            raise DubberError(str(exc), stage="subtitles") from exc
        self.ctx.save_json("subtitle_info.json", info)
        self.ctx.update(subtitle_info=info)
        for warning in info.get("warnings", []):
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="subtitles")
        self.ctx.register_artifact("subtitles", "output_en.srt")
        self.ctx.register_artifact("ass", "output_en.ass")
        if self.options.bilingual:
            self.ctx.register_artifact("bilingual_subtitles", "output_bilingual.srt")
        return info

    def _stage_render(self) -> dict[str, Any]:
        source = self.ctx.manager.artifact_path(self.ctx.job_id, "source").path
        output = self.root / "output_dubbed.mp4"
        subtitle_info = self.ctx.record.get("subtitle_info") or self.ctx.read_json("subtitle_info.json", {})
        if self.options.subtitle_mode == "soft":
            self.ctx.log("Copying video stream and muxing soft mov_text English subtitles")
            mux_soft_subtitles(
                source,
                self.root / "mixed_audio.wav",
                self.root / "output_en.srt",
                output,
                language_code=subtitle_language_code(self.options.target_language),
            )
        else:
            font_dir = self.root / subtitle_info["font_dir"] if subtitle_info.get("font_dir") else None
            self.ctx.log(f"Rendering {self.options.subtitle_mode} subtitle mask and burning ASS subtitles")
            render_burned_video(
                source,
                self.root / "mixed_audio.wav",
                self.root / "output_en.ass",
                output,
                self.root / "render_filter.txt",
                mode=self.options.subtitle_mode,
                mask_height_ratio=self.options.mask_height_ratio,
                mask_opacity=self.options.mask_opacity,
                blur_strength=self.options.blur_strength,
                font_dir=font_dir,
                width=int(self.ctx.record["media"].get("width") or 0),
                height=int(self.ctx.record["media"].get("height") or 0),
                duration=float(self.ctx.record["media"]["duration"]),
                progress=lambda fraction: self.ctx.progress("render", fraction),
            )
        try:
            output_media = probe_media(output)
        except DubberError as exc:
            raise DubberError(
                "Rendered output failed final ffprobe validation; refusing to report success",
                stage="render",
                details=exc.details,
            ) from exc
        self.ctx.save_json("output_probe.json", output_media.model_dump(mode="json"))
        decode = validate_full_decode(output)
        self.ctx.save_json("decode_validation.json", decode)
        if not decode["valid"]:
            raise DubberError(
                "Final video failed full decode validation",
                stage="render",
                details="\n".join(decode.get("errors", []))[-6000:],
            )
        self.ctx.log(f"Full decode validation passed in {decode['elapsed_seconds']}s", stage="render")
        expected_duration = float(self.ctx.record["media"]["duration"])
        if abs(output_media.duration - expected_duration) > 0.75:
            warning = (
                f"Output duration {output_media.duration:.3f}s differs from source {expected_duration:.3f}s"
            )
            self.ctx.warning(warning)
            self.ctx.log(warning, level="warning", stage="render")
        self.ctx.register_artifact("video", "output_dubbed.mp4")
        return {
            "output": "output_dubbed.mp4",
            "duration": output_media.duration,
            "width": output_media.width,
            "height": output_media.height,
            "video_codec": output_media.video_codec,
            "audio_codec": output_media.audio_codec,
        }

    def _stage_report(self) -> dict[str, Any]:
        record = self.ctx.record
        report = write_report(self.root, record, status="completed")
        self.ctx.register_artifact("report", "report.json")
        from dubber.quality import build_quality_report

        quality = build_quality_report(self.root, self.ctx.record)
        self.ctx.update(
            quality_summary={
                "acceptance": quality["acceptance"],
                "total": quality["alignment_metrics"]["total_segments"],
                "placed": quality["alignment_metrics"]["success_count"],
                "skipped": quality["alignment_metrics"]["skipped_count"],
                "failed": quality["alignment_metrics"]["failed_count"],
                "overlaps": quality["alignment_metrics"]["overlap_count"],
                "truncations": quality["alignment_metrics"]["truncation_count"],
            }
        )
        self.ctx.register_artifact("quality_report", "quality_report.json")
        self.ctx.register_artifact("quality_report_md", "quality_report.md")
        self.ctx.log("Processing report written")
        return {
            "report": "report.json",
            "mock_used": report["mock_used"],
            "warning_count": len(report["warnings"]),
            "failure_count": len(report["failures"]),
            "quality_acceptance": quality["acceptance"],
        }
