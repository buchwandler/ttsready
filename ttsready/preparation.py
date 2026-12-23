"""Source-neutral orchestration around spokenform's explicit-language API."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

import phrasplit
import spokenform

from .errors import InvalidUnitError, MappingError, PreparationError
from .identifiers import source_change_id
from .linguistic import validate_linguistic_tokens
from .models import (
    LinguisticToken,
    PreparationIssue,
    PreparationProfile,
    PreparationResult,
    PreparationStats,
    PreparedRun,
    PreparedUnit,
    ProtectedSpan,
    SentenceSpan,
    SourceOutputMap,
    SpeechOverride,
    SpokenChange,
    TextChunk,
    TextUnit,
    UnitContext,
)
from .overrides import overlaps as _overlaps
from .overrides import resolve_overrides
from .progress import (
    PreparationProgressCallback,
    PreparationProgressEvent,
    notify,
)
from .reproducibility import (
    override_fingerprint,
    prepared_fingerprint,
    profile_fingerprint,
    runtime_fingerprint,
)


def _backend_options(profile: PreparationProfile, *, strict: bool) -> dict[str, Any]:
    return {
        "use_spacy": profile.use_spacy,
        "symbol_mode": profile.symbol_mode,
        "normalize_unicode": profile.normalize_unicode,
        "normalize_whitespace": profile.normalize_whitespace,
        "strip_outer_whitespace": profile.strip_outer_whitespace,
        "collapse_horizontal_whitespace": profile.collapse_horizontal_whitespace,
        "normalize_line_whitespace": profile.normalize_line_whitespace,
        "collapse_blank_lines": profile.collapse_blank_lines,
        "generic_acronym_mode": profile.generic_acronym_mode,
        "sequence_fallback_mode": profile.sequence_fallback_mode,
        "expand_abbreviations": profile.expand_abbreviations,
        "expand_structured": profile.expand_structured,
        "expand_numbers": profile.expand_numbers,
        "strict": strict,
    }


def _replacement_value(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _normalize_backend_changes(
    unit: TextUnit,
    backend: Any,
) -> tuple[tuple[Any, ...], ...]:
    output = getattr(backend, "spoken_text", getattr(backend, "text", None))
    if not isinstance(output, str):
        raise MappingError("spokenform result does not expose spoken_text")
    raw_changes = getattr(backend, "source_replacements", None)
    if raw_changes is None:
        raise MappingError("spokenform result does not expose source_replacements")

    normalized: list[tuple[Any, ...]] = []
    cursor = 0
    delta = 0
    for item in sorted(
        raw_changes, key=lambda value: _replacement_value(value, "source_start", -1)
    ):
        start = _replacement_value(item, "source_start")
        end = _replacement_value(item, "source_end")
        source = _replacement_value(item, "source")
        replacement = _replacement_value(item, "replacement")
        if not isinstance(start, int) or not isinstance(end, int) or not isinstance(source, str):
            raise MappingError("spokenform returned a malformed source replacement")
        if (
            not isinstance(replacement, str)
            or start < cursor
            or end <= start
            or end > len(unit.text)
        ):
            raise MappingError(
                "spokenform returned overlapping or out-of-range source replacements"
            )
        if unit.text[start:end] != source:
            raise MappingError("spokenform source replacement does not match the input text")
        expected_start = start + delta
        expected_end = expected_start + len(replacement)
        if output[expected_start:expected_end] != replacement:
            raise MappingError("spokenform output span does not select its reported replacement")
        reported_start = _replacement_value(item, "output_start", expected_start)
        reported_end = _replacement_value(item, "output_end", expected_end)
        if reported_start != expected_start or reported_end != expected_end:
            raise MappingError("spokenform output coordinates are inconsistent with source edits")
        normalized.append((start, end, source, replacement, item))
        cursor = end
        delta += len(replacement) - (end - start)

    reconstructed = apply_changes(
        unit.text,
        tuple(
            _temporary_change(unit.id, start, end, source, replacement)
            for start, end, source, replacement, _item in normalized
        ),
    )
    if reconstructed != output:
        raise MappingError("spokenform changes do not reconstruct its spoken_text")
    return tuple(normalized)


def _temporary_change(
    unit_id: str, start: int, end: int, source: str, replacement: str
) -> SpokenChange:
    return SpokenChange(
        id="temporary",
        unit_id=unit_id,
        source_start=start,
        source_end=end,
        output_start=0,
        output_end=len(replacement),
        source=source,
        replacement=replacement,
    )


def _verify_protected_spans(
    unit: TextUnit,
    changes: tuple[tuple[Any, ...], ...],
    spoken_text: str,
) -> None:
    for span in unit.protected_spans:
        if any(_overlaps((item[0], item[1]), (span.start, span.end)) for item in changes):
            raise MappingError("spokenform changed a caller-protected source span")
        shift = sum(
            len(replacement) - (end - start)
            for start, end, _source, replacement, _item in changes
            if end <= span.start
        )
        output_start = span.start + shift
        if (
            spoken_text[output_start : output_start + (span.end - span.start)]
            != unit.text[span.start : span.end]
        ):
            raise MappingError("spokenform altered text inside a caller-protected span")


def _sentence_spans(text: str, language: str) -> tuple[SentenceSpan, ...]:
    if not text:
        return ()
    try:
        segments = phrasplit.split_with_offsets(
            text,
            mode="sentence",
            use_spacy=False,
            language=language,
            apply_corrections=False,
        )
    except Exception:
        return (SentenceSpan(0, text, 0, len(text)),)
    spans = tuple(
        SentenceSpan(index, segment.text, segment.char_start, segment.char_end)
        for index, segment in enumerate(segments)
    )
    if any(text[span.start : span.end] != span.text for span in spans):
        raise MappingError("sentence splitter returned inconsistent source coordinates")
    return spans or (SentenceSpan(0, text, 0, len(text)),)


def _change_from_backend(
    unit: TextUnit,
    normalized: tuple[Any, ...],
) -> tuple[
    int, int, str, str, tuple[str, ...], str, str | None, str | None, str | None, Mapping[str, Any]
]:
    start, end, source, replacement, item = normalized
    stages = tuple(str(stage) for stage in (_replacement_value(item, "stages", ()) or ()))
    language = _replacement_value(item, "language")
    evidence: dict[str, Any] = {"origin": "spokenform", "language": unit.language}
    for name in ("recognition_evidence", "evidence_source", "evidence_score", "evidence_cues"):
        value = _replacement_value(item, name)
        if value is not None:
            evidence[name] = list(value) if name == "evidence_cues" else value
    return (
        start,
        end,
        source,
        replacement,
        stages,
        str(_replacement_value(item, "kind", "normalization")),
        _replacement_value(item, "rule"),
        _replacement_value(item, "recognition_domain"),
        language,
        evidence,
    )


@dataclass(frozen=True, slots=True)
class _BackendPreparation:
    spoken_text: str
    replacements: tuple[tuple[Any, ...], ...]
    issues: tuple[PreparationIssue, ...]
    source_map: SourceOutputMap


@dataclass(frozen=True, slots=True)
class _InitialismSeed:
    language_key: str
    surface: str
    spoken: str
    change_id: str
    rule: str
    unit_id: str
    source_start: int


def _spokenform_annotations(
    text: str,
    tokens: tuple[LinguisticToken, ...],
) -> tuple[spokenform.TokenAnnotation, ...]:
    return tuple(
        spokenform.TokenAnnotation(
            start=token.start,
            end=token.end,
            text=token.text,
            pos=token.pos,
            tag=token.tag,
            lemma=token.lemma,
            language=token.language,
        )
        for token in tokens
    )


def _source_output_map(backend: object) -> SourceOutputMap:
    offset_map = getattr(backend, "offset_map", None)
    if offset_map is None:
        raise MappingError("spokenform result does not expose offset_map")
    try:
        return SourceOutputMap(
            source_length=offset_map.source_length,
            output_length=offset_map.output_length,
            source_left=tuple(offset_map.source_left),
            source_right=tuple(offset_map.source_right),
            output_left=tuple(offset_map.output_left),
            output_right=tuple(offset_map.output_right),
        )
    except Exception as exc:
        raise MappingError(f"spokenform result exposes a malformed offset_map: {exc}") from exc


def _verify_source_output_map(
    unit: TextUnit,
    replacements: tuple[tuple[Any, ...], ...],
    source_map: SourceOutputMap,
) -> None:
    source_cursor = 0
    output_cursor = 0
    previous_edit = False
    deleted_output_boundaries: set[int] = set()

    def require_boundary(
        actual_left: int,
        actual_right: int,
        expected_left: int,
        expected_right: int,
        direction: str,
        position: int,
    ) -> None:
        if actual_left != expected_left or actual_right != expected_right:
            raise MappingError(
                f"spokenform offset_map disagrees with reported replacements at "
                f"{direction} boundary {position}"
            )

    for start, end, _source, replacement, _item in replacements:
        output_start = output_cursor + (start - source_cursor)
        output_end = output_start + len(replacement)

        for position in range(source_cursor, start):
            expected = output_cursor + (position - source_cursor)
            require_boundary(
                source_map.source_left[position],
                source_map.source_right[position],
                expected,
                expected,
                "source",
                position,
            )
        if not previous_edit or start > source_cursor:
            require_boundary(
                source_map.source_left[start],
                source_map.source_right[start],
                output_start,
                output_end,
                "source",
                start,
            )
        require_boundary(
            source_map.source_left[end],
            source_map.source_right[end],
            output_end,
            output_end,
            "source",
            end,
        )

        for position in range(output_cursor, output_start):
            if position in deleted_output_boundaries:
                continue
            expected = source_cursor + (position - output_cursor)
            require_boundary(
                source_map.output_left[position],
                source_map.output_right[position],
                expected,
                expected,
                "output",
                position,
            )
        if output_end > output_start:
            if not previous_edit or output_start > output_cursor:
                require_boundary(
                    source_map.output_left[output_start],
                    source_map.output_right[output_start],
                    start,
                    end,
                    "output",
                    output_start,
                )
            require_boundary(
                source_map.output_left[output_end],
                source_map.output_right[output_end],
                end,
                end,
                "output",
                output_end,
            )
        else:
            deleted_output_boundaries.add(output_start)

        source_cursor = end
        output_cursor = output_end
        previous_edit = True

    for position in range(source_cursor, len(unit.text) + 1):
        expected = output_cursor + (position - source_cursor)
        require_boundary(
            source_map.source_left[position],
            source_map.source_right[position],
            expected,
            expected,
            "source",
            position,
        )
    for position in range(output_cursor, source_map.output_length + 1):
        if position in deleted_output_boundaries:
            continue
        expected = source_cursor + (position - output_cursor)
        require_boundary(
            source_map.output_left[position],
            source_map.output_right[position],
            expected,
            expected,
            "output",
            position,
        )


def _prepare_backend(
    unit: TextUnit,
    profile: PreparationProfile,
    *,
    strict: bool,
    protected_spans: Iterable[tuple[int, int]] = (),
    annotations: tuple[Any, ...] | None = None,
    preserve_run_boundaries: bool = False,
) -> _BackendPreparation:
    backend_spans = tuple(protected_spans)
    try:
        backend = spokenform.prepare_language(
            unit.text,
            language=unit.language,
            protected_spans=backend_spans,
            annotations=annotations,
            preserve_run_boundaries=preserve_run_boundaries,
            **_backend_options(profile, strict=strict),
        )
    except Exception as exc:
        raise PreparationError(f"spokenform failed to prepare unit {unit.id!r}: {exc}") from exc

    spoken_text = getattr(backend, "spoken_text", getattr(backend, "text", None))
    if not isinstance(spoken_text, str):
        raise MappingError("spokenform result does not expose spoken_text")
    replacements = _normalize_backend_changes(unit, backend)
    _verify_protected_spans(unit, replacements, spoken_text)
    source_map = _source_output_map(backend)
    if source_map.source_length != len(unit.text) or source_map.output_length != len(spoken_text):
        raise MappingError("spokenform offset_map lengths do not match source and spoken text")
    _verify_source_output_map(unit, replacements, source_map)

    issues = tuple(
        PreparationIssue(
            code="spokenform.warning",
            severity="warning",
            unit_id=unit.id,
            source_start=None,
            source_end=None,
            text=None,
            message=str(warning),
            provenance={"origin": "spokenform", "language": unit.language},
        )
        for warning in (getattr(backend, "warnings", ()) or ())
    )
    return _BackendPreparation(spoken_text, replacements, issues, source_map)


def _prepare_unit(
    unit: TextUnit,
    overrides: tuple[SpeechOverride, ...],
    profile: PreparationProfile,
    *,
    strict: bool,
) -> PreparedUnit:
    resolved, resolution_issues = resolve_overrides(unit, overrides)
    backend_spans = tuple((span.start, span.end) for span in unit.protected_spans) + tuple(
        (match.start, match.end) for match in resolved
    )

    backend_result = _prepare_backend(
        unit,
        profile,
        strict=strict,
        protected_spans=backend_spans,
        annotations=(
            _spokenform_annotations(unit.text, unit.linguistic_tokens)
            if unit.linguistic_tokens
            else None
        ),
        preserve_run_boundaries=False,
    )
    backend_text = backend_result.spoken_text
    backend_changes = backend_result.replacements
    for match in resolved:
        start, end = match.start, match.end
        if any(_overlaps((start, end), (item[0], item[1])) for item in backend_changes):
            raise MappingError("spokenform changed a source span reserved for an explicit override")

    replacements: list[tuple[Any, ...]] = [
        _change_from_backend(unit, item) for item in backend_changes
    ]
    for match in resolved:
        start, end, override = match.start, match.end, match.override
        replacements.append(
            (
                start,
                end,
                unit.text[start:end],
                override.spoken,
                ("override",),
                "override",
                None,
                None,
                None,
                {
                    "origin": "override",
                    "override_id": str(override.id),
                    **dict(override.provenance),
                },
            )
        )
    replacements.sort(key=lambda item: (item[0], item[1]))

    changes: list[SpokenChange] = []
    cursor = 0
    output_parts: list[str] = []
    output_offset = 0
    for item in replacements:
        start, end, source, replacement, stages, kind, rule, domain, language, provenance = item
        if start < cursor:
            raise MappingError("backend and override changes overlap in source coordinates")
        output_parts.append(unit.text[cursor:start])
        output_offset += start - cursor
        out_start = output_offset
        output_parts.append(replacement)
        output_offset += len(replacement)
        out_end = output_offset
        change_id = source_change_id(
            unit.id,
            source_start=start,
            source_end=end,
            source=source,
        )
        changes.append(
            SpokenChange(
                id=change_id,
                unit_id=unit.id,
                source_start=start,
                source_end=end,
                output_start=out_start,
                output_end=out_end,
                source=source,
                replacement=replacement,
                stages=stages,
                kind=kind,
                rule=rule,
                recognition_domain=domain,
                provenance=provenance,
                language=language,
            )
        )
        cursor = end
    output_parts.append(unit.text[cursor:])
    spoken_text = "".join(output_parts)
    if not resolved and spoken_text != backend_text:
        raise MappingError(
            "ttsready merge differs from spokenform output without explicit overrides"
        )
    if apply_changes(unit.text, tuple(changes)) != spoken_text:
        raise MappingError("merged source-relative changes do not reconstruct spoken_text")

    issues = list(resolution_issues)
    issues.extend(backend_result.issues)
    context = UnitContext(
        unit_id=unit.id,
        role=unit.role,
        language=unit.language,
        source_text=unit.text,
        spoken_text=spoken_text,
        source_sentences=_sentence_spans(unit.text, unit.language),
        spoken_sentences=_sentence_spans(spoken_text, unit.language),
    )
    prepared = PreparedUnit(
        unit_id=unit.id,
        source_text=unit.text,
        spoken_text=spoken_text,
        language=unit.language,
        role=unit.role,
        changes=tuple(changes),
        issues=tuple(issues),
        context=context,
    )
    from .qa import _check_prepared_unit

    return _check_prepared_unit(unit, prepared, profile, strict=strict)


_INITIALISM_SEED_RULE = "sequence.parenthesized-initialism"
_CONSISTENCY_RULE = "ttsready.initialism-consistency"


def _language_key(language: str) -> str:
    return language.strip().replace("_", "-").casefold()


def _grapheme_clusters(text: str) -> tuple[str, ...]:
    clusters: list[str] = []
    for character in text:
        if clusters and unicodedata.category(character).startswith("M"):
            clusters[-1] += character
        else:
            clusters.append(character)
    return tuple(clusters)


def _is_letter_spelling(surface: str, spoken: str) -> bool:
    source_graphemes = _grapheme_clusters(surface)
    spoken_parts = spoken.split()
    if len(source_graphemes) < 2 or len(spoken_parts) != len(source_graphemes):
        return False
    for source_grapheme, spoken_part in zip(source_graphemes, spoken_parts, strict=True):
        source_letter = unicodedata.normalize("NFC", source_grapheme)
        spoken_letter = unicodedata.normalize("NFC", spoken_part)
        if not source_letter.isalpha() or not spoken_letter.isalpha():
            return False
        if len(_grapheme_clusters(spoken_part)) != 1:
            return False
        if source_letter.casefold() != spoken_letter.casefold():
            return False
    return True


def _collect_initialism_seeds(
    units: tuple[TextUnit, ...], prepared: tuple[PreparedUnit, ...]
) -> tuple[dict[tuple[str, str], _InitialismSeed], dict[str, tuple[PreparationIssue, ...]]]:
    grouped: dict[tuple[str, str], list[_InitialismSeed]] = {}
    for source_unit, prepared_unit in zip(units, prepared, strict=True):
        for change in prepared_unit.changes:
            if (
                change.rule != _INITIALISM_SEED_RULE
                or change.provenance.get("origin") != "spokenform"
                or not _is_letter_spelling(change.source, change.replacement)
            ):
                continue
            seed = _InitialismSeed(
                language_key=_language_key(source_unit.language),
                surface=change.source,
                spoken=change.replacement,
                change_id=change.id,
                rule=_INITIALISM_SEED_RULE,
                unit_id=source_unit.id,
                source_start=change.source_start,
            )
            grouped.setdefault((seed.language_key, seed.surface), []).append(seed)

    seeds: dict[tuple[str, str], _InitialismSeed] = {}
    issues_by_unit: dict[str, list[PreparationIssue]] = {}
    for (language_key, surface), candidates in sorted(grouped.items()):
        pronunciations = {candidate.spoken for candidate in candidates}
        if len(pronunciations) != 1:
            ordered = sorted(
                candidates,
                key=lambda item: (item.unit_id, item.source_start, item.change_id, item.spoken),
            )
            issue = PreparationIssue(
                code="ttsready.initialism_conflict",
                severity="warning",
                unit_id=ordered[0].unit_id,
                source_start=None,
                source_end=None,
                text=None,
                message=(
                    f"Conflicting initialism pronunciation evidence for {surface!r} in "
                    f"language {language_key!r}; consistency was not applied."
                ),
                provenance={
                    "origin": "ttsready.consistency",
                    "seed_rule": _INITIALISM_SEED_RULE,
                    "seed_surface": surface,
                    "seed_change_ids": ", ".join(sorted({item.change_id for item in candidates})),
                },
            )
            issues_by_unit.setdefault(issue.unit_id, []).append(issue)
            continue
        seeds[(language_key, surface)] = min(
            candidates,
            key=lambda item: (item.change_id, item.unit_id, item.source_start),
        )

    return seeds, {
        unit_id: tuple(sorted(items, key=lambda issue: (issue.code, issue.message)))
        for unit_id, items in issues_by_unit.items()
    }


def _is_consistency_word_character(character: str) -> bool:
    category = unicodedata.category(character)
    return category[0] in {"L", "M", "N"} or category in {"Pc", "Pd"} or character in {"'", "’"}


def _consistency_changes(
    unit: TextUnit,
    prepared: PreparedUnit,
    seeds: Mapping[tuple[str, str], _InitialismSeed],
) -> tuple[SpokenChange, ...]:
    language_key = _language_key(unit.language)
    english = language_key.split("-", 1)[0] == "en"
    applicable = sorted(
        (seed for (key_language, _surface), seed in seeds.items() if key_language == language_key),
        key=lambda seed: (seed.surface, seed.spoken, seed.change_id),
    )
    occupied = [(change.source_start, change.source_end) for change in prepared.changes]
    occupied.extend((span.start, span.end) for span in unit.protected_spans)
    generated: list[SpokenChange] = []
    for seed in applicable:
        for match in re.finditer(re.escape(seed.surface), unit.text):
            start, stem_end = match.span()
            if start and _is_consistency_word_character(unit.text[start - 1]):
                continue
            suffix = ""
            if english and unit.text[stem_end : stem_end + 2] in {"'s", "’s"}:
                suffix = unit.text[stem_end : stem_end + 2]
            end = stem_end + len(suffix)
            if end < len(unit.text) and _is_consistency_word_character(unit.text[end]):
                continue
            span = (start, end)
            if any(_overlaps(span, existing) for existing in occupied):
                continue

            source = unit.text[start:end]
            generated.append(
                SpokenChange(
                    id=source_change_id(
                        unit.id,
                        source_start=start,
                        source_end=end,
                        source=source,
                    ),
                    unit_id=unit.id,
                    source_start=start,
                    source_end=end,
                    output_start=0,
                    output_end=len(seed.spoken + suffix),
                    source=source,
                    replacement=seed.spoken + suffix,
                    stages=("consistency",),
                    kind="consistency",
                    rule=_CONSISTENCY_RULE,
                    provenance={
                        "origin": "ttsready.consistency",
                        "seed_change_id": seed.change_id,
                        "seed_rule": seed.rule,
                        "seed_surface": seed.surface,
                    },
                    language=unit.language,
                )
            )
            occupied.append(span)
    return tuple(sorted(generated, key=lambda change: (change.source_start, change.source_end)))


def _rebuild_consistent_unit(
    unit: TextUnit,
    prepared: PreparedUnit,
    additions: tuple[SpokenChange, ...],
    extra_issues: tuple[PreparationIssue, ...],
    profile: PreparationProfile,
    *,
    strict: bool,
) -> PreparedUnit:
    changes = sorted(
        (*prepared.changes, *additions),
        key=lambda change: (change.source_start, change.source_end),
    )
    cursor = 0
    output_offset = 0
    output_parts: list[str] = []
    rebuilt_changes: list[SpokenChange] = []
    for change in changes:
        if change.source_start < cursor or change.source_end > len(unit.text):
            raise MappingError("consistency changes overlap or fall outside the source text")
        if unit.text[change.source_start : change.source_end] != change.source:
            raise MappingError("consistency change source does not match the input text")
        output_parts.append(unit.text[cursor : change.source_start])
        output_offset += change.source_start - cursor
        output_start = output_offset
        output_parts.append(change.replacement)
        output_offset += len(change.replacement)
        rebuilt_changes.append(replace(change, output_start=output_start, output_end=output_offset))
        cursor = change.source_end
    output_parts.append(unit.text[cursor:])
    spoken_text = "".join(output_parts)
    rebuilt_change_tuple = tuple(rebuilt_changes)
    if apply_changes(unit.text, rebuilt_change_tuple) != spoken_text:
        raise MappingError("rebuilt consistency changes do not reconstruct spoken_text")

    issues = tuple(
        issue for issue in prepared.issues if issue.provenance.get("origin") != "ttsready.qa"
    )
    context = UnitContext(
        unit_id=unit.id,
        role=unit.role,
        language=unit.language,
        source_text=unit.text,
        spoken_text=spoken_text,
        source_sentences=prepared.context.source_sentences,
        spoken_sentences=_sentence_spans(spoken_text, unit.language),
    )
    rebuilt = PreparedUnit(
        unit_id=unit.id,
        source_text=unit.text,
        spoken_text=spoken_text,
        language=unit.language,
        role=unit.role,
        changes=rebuilt_change_tuple,
        issues=(*issues, *extra_issues),
        context=context,
    )
    from .qa import _check_prepared_unit

    return _check_prepared_unit(unit, rebuilt, profile, strict=strict)


def _apply_initialism_consistency(
    units: tuple[TextUnit, ...],
    first_pass: tuple[PreparedUnit, ...],
    seeds: Mapping[tuple[str, str], _InitialismSeed],
    issues_by_unit: Mapping[str, tuple[PreparationIssue, ...]],
    profile: PreparationProfile,
    *,
    strict: bool,
) -> tuple[PreparedUnit, ...]:
    final: list[PreparedUnit] = []
    for unit, prepared in zip(units, first_pass, strict=True):
        additions = _consistency_changes(unit, prepared, seeds)
        extra_issues = issues_by_unit.get(unit.id, ())
        if additions:
            final.append(
                _rebuild_consistent_unit(
                    unit,
                    prepared,
                    additions,
                    extra_issues,
                    profile,
                    strict=strict,
                )
            )
        elif extra_issues:
            final.append(replace(prepared, issues=(*prepared.issues, *extra_issues)))
        else:
            final.append(prepared)
    return tuple(final)


def apply_changes(text: str, changes: Iterable[SpokenChange]) -> str:
    """Apply source-relative changes, rejecting stale or overlapping coordinates."""
    ordered = tuple(sorted(changes, key=lambda item: (item.source_start, item.source_end)))
    parts: list[str] = []
    cursor = 0
    for change in ordered:
        if change.source_start < cursor or change.source_end > len(text):
            raise MappingError("changes overlap or fall outside the supplied source text")
        if text[change.source_start : change.source_end] != change.source:
            raise MappingError("change source does not match the supplied source text")
        parts.append(text[cursor : change.source_start])
        parts.append(change.replacement)
        cursor = change.source_end
    parts.append(text[cursor:])
    return "".join(parts)


def prepare_text(
    text: str,
    *,
    language: str,
    unit_id: str = "text",
    role: str = "prose",
    protected_spans: Iterable[ProtectedSpan | tuple[int, int]] = (),
    overrides: Iterable[SpeechOverride] = (),
    metadata: Mapping[str, Any] | None = None,
    profile: PreparationProfile | None = None,
    strict: bool = False,
    linguistic_tokens: Iterable[LinguisticToken] = (),
) -> PreparedUnit:
    """Prepare one caller-owned text unit without reading or writing any files."""
    unit = TextUnit(
        id=unit_id,
        text=text,
        language=language,
        role=role,
        protected_spans=tuple(
            span if isinstance(span, ProtectedSpan) else ProtectedSpan(*span)
            for span in protected_spans
        ),
        metadata=metadata or {},
        linguistic_tokens=tuple(linguistic_tokens),
    )
    effective_profile = PreparationProfile() if profile is None else profile
    if not isinstance(effective_profile, PreparationProfile):
        raise PreparationError("profile must be a PreparationProfile")
    return _prepare_unit(
        unit,
        tuple(overrides),
        effective_profile,
        strict=strict,
    )


def prepare_run(
    text: str,
    *,
    language: str,
    unit_id: str = "run",
    protected_spans: Iterable[ProtectedSpan | tuple[int, int]] = (),
    linguistic_tokens: Iterable[LinguisticToken] = (),
    profile: PreparationProfile | None = None,
    strict: bool = False,
    preserve_run_boundaries: bool = False,
) -> PreparedRun:
    """Prepare one source-relative run for a caller-owned speech pipeline.

    Explicit linguistic tokens take precedence over Spokenform's optional
    internal spaCy analysis; TTSReady never loads or receives a provider object.
    """
    unit = TextUnit(
        id=unit_id,
        text=text,
        language=language,
        protected_spans=tuple(
            span if isinstance(span, ProtectedSpan) else ProtectedSpan(*span)
            for span in protected_spans
        ),
    )
    effective_profile = PreparationProfile() if profile is None else profile
    if not isinstance(effective_profile, PreparationProfile):
        raise PreparationError("profile must be a PreparationProfile")
    if not isinstance(preserve_run_boundaries, bool):
        raise TypeError("preserve_run_boundaries must be a bool")

    tokens = validate_linguistic_tokens(unit.text, linguistic_tokens)
    annotations = _spokenform_annotations(unit.text, tokens) if tokens else None
    backend = _prepare_backend(
        unit,
        effective_profile,
        strict=strict,
        protected_spans=tuple((span.start, span.end) for span in unit.protected_spans),
        annotations=annotations,
        preserve_run_boundaries=preserve_run_boundaries,
    )

    changes: list[SpokenChange] = []
    delta = 0
    for normalized in backend.replacements:
        (
            start,
            end,
            source,
            replacement,
            stages,
            kind,
            rule,
            domain,
            change_language,
            provenance,
        ) = _change_from_backend(unit, normalized)
        output_start = start + delta
        output_end = output_start + len(replacement)
        changes.append(
            SpokenChange(
                id=source_change_id(
                    unit.id,
                    source_start=start,
                    source_end=end,
                    source=source,
                ),
                unit_id=unit.id,
                source_start=start,
                source_end=end,
                output_start=output_start,
                output_end=output_end,
                source=source,
                replacement=replacement,
                stages=stages,
                kind=kind,
                rule=rule,
                recognition_domain=domain,
                provenance=provenance,
                language=change_language,
            )
        )
        delta += len(replacement) - (end - start)

    return PreparedRun(
        unit_id=unit.id,
        source_text=unit.text,
        spoken_text=backend.spoken_text,
        language=unit.language,
        changes=tuple(changes),
        issues=backend.issues,
        source_map=backend.source_map,
    )


def prepare_units(
    units: Iterable[TextUnit],
    *,
    overrides: Iterable[SpeechOverride] = (),
    profile: PreparationProfile | None = None,
    strict: bool = False,
    on_progress: PreparationProgressCallback | None = None,
) -> PreparationResult:
    """Prepare ordered caller-owned units with pure aggregate fingerprints."""
    unit_list = tuple(units)
    if any(not isinstance(unit, TextUnit) for unit in unit_list):
        raise InvalidUnitError("prepare_units accepts only TextUnit values")
    identifiers = [unit.id for unit in unit_list]
    if len(identifiers) != len(set(identifiers)):
        raise InvalidUnitError("TextUnit IDs must be unique within one preparation result")
    override_list = tuple(overrides)
    if any(not isinstance(item, SpeechOverride) for item in override_list):
        raise PreparationError("overrides must contain only SpeechOverride values")
    effective_profile = PreparationProfile() if profile is None else profile
    if not isinstance(effective_profile, PreparationProfile):
        raise PreparationError("profile must be a PreparationProfile")

    prepared_list: list[PreparedUnit] = []
    total = len(unit_list)
    for index, unit in enumerate(unit_list):
        notify(
            on_progress,
            PreparationProgressEvent(
                kind="unit.started",
                completed=index,
                total=total,
                unit_id=unit.id,
                language=unit.language,
                role=unit.role,
            ),
        )
        prepared_unit = _prepare_unit(unit, override_list, effective_profile, strict=strict)
        prepared_list.append(prepared_unit)
        notify(
            on_progress,
            PreparationProgressEvent(
                kind="unit.completed",
                completed=index + 1,
                total=total,
                unit_id=unit.id,
                language=unit.language,
                role=unit.role,
            ),
        )
    prepared = tuple(prepared_list)
    first_pass_prepared = tuple(prepared_list)
    seeds, conflict_issues = _collect_initialism_seeds(unit_list, first_pass_prepared)
    prepared = _apply_initialism_consistency(
        unit_list,
        first_pass_prepared,
        seeds,
        conflict_issues,
        effective_profile,
        strict=strict,
    )
    changes = tuple(change for unit in prepared for change in unit.changes)
    issues = tuple(issue for unit in prepared for issue in unit.issues)
    stages = Counter(stage for change in changes for stage in change.stages)
    rules = Counter(change.rule for change in changes if change.rule is not None)
    domains = Counter(change.recognition_domain for change in changes if change.recognition_domain)
    stats = PreparationStats(
        units_processed=len(prepared),
        units_changed=sum(unit.changed for unit in prepared),
        changes=len(changes),
        stage_edits=dict(stages),
        rules=dict(rules),
        recognition_domains=dict(domains),
        structured_numeric_edits=sum(
            "structured" in change.stages or change.kind == "structured" for change in changes
        ),
        source_digit_replacements=sum(
            any(char.isdigit() for char in change.source) for change in changes
        ),
        warning_count=sum(issue.severity == "warning" for issue in issues),
        error_count=sum(issue.severity == "error" for issue in issues),
    )
    profile_hash = profile_fingerprint(effective_profile)
    override_hash = override_fingerprint(override_list)
    runtime_hash = runtime_fingerprint()
    return PreparationResult(
        units=prepared,
        changes=changes,
        issues=issues,
        stats=stats,
        profile_fingerprint=profile_hash,
        override_fingerprint=override_hash,
        runtime_fingerprint=runtime_hash,
        prepared_fingerprint=prepared_fingerprint(prepared),
    )


def split_prepared_text(
    text: str,
    *,
    language: str,
    max_chars: int,
) -> tuple[TextChunk, ...]:
    """Split text into sentence-aware chunks with exact offsets into ``text``."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if not language:
        raise ValueError("language must be non-empty")
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    if not text:
        return ()
    segments = phrasplit.split_with_offsets(
        text,
        mode="sentence",
        use_spacy=False,
        language=language,
        apply_corrections=False,
        max_chars=max_chars,
    )
    if not segments:
        return (TextChunk(text, 0, len(text), 0),)
    chunks: list[TextChunk] = []
    for index, segment in enumerate(segments):
        start = 0 if index == 0 else segment.char_start
        end = segments[index + 1].char_start if index + 1 < len(segments) else len(text)
        if text[start:end] == "":
            continue
        chunks.append(TextChunk(text[start:end], start, end, len(chunks)))
    return tuple(chunks)


__all__ = ["apply_changes", "prepare_run", "prepare_text", "prepare_units", "split_prepared_text"]
