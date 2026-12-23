from types import SimpleNamespace

import pytest
from spokenform import TokenAnnotation
from spokenform.mapping import OffsetMap

from ttsready.errors import (
    InvalidUnitError,
    MappingError,
    OverrideConflictError,
    PreparationError,
)
from ttsready.models import (
    LinguisticToken,
    OverrideScope,
    PreparationProfile,
    ProtectedSpan,
    SpeechOverride,
    TextUnit,
)
from ttsready.preparation import apply_changes, prepare_run, prepare_text, prepare_units


def _assert_exact_mapping(prepared):
    assert apply_changes(prepared.source_text, prepared.changes) == prepared.spoken_text
    for change in prepared.changes:
        assert prepared.source_text[change.source_start : change.source_end] == change.source
        assert prepared.spoken_text[change.output_start : change.output_end] == change.replacement


def test_prepare_text_returns_exact_source_and_output_changes():
    prepared = prepare_text("2 kg", language="en-US", unit_id="caller/unit-7", role="caption")

    assert prepared.spoken_text == "two kilograms"
    assert prepared.unit_id == "caller/unit-7"
    assert prepared.role == "caption"
    assert len(prepared.changes) == 1
    change = prepared.changes[0]
    assert (change.source_start, change.source_end) == (0, 4)
    assert (change.output_start, change.output_end) == (0, 13)
    assert change.stages == ("structured",)
    assert change.rule == "en.quantity"
    assert change.recognition_domain == "quantities"
    assert change.provenance["origin"] == "spokenform"
    assert change.provenance["language"] == "en-US"
    assert change.language == "en"
    _assert_exact_mapping(prepared)


def test_prepare_text_preserves_caller_formatting_by_default():
    text = "  A sentence.\n\n"
    prepared = prepare_text(text, language="en-US")
    assert prepared.spoken_text.endswith("\n\n")
    assert prepared.spoken_text.startswith("  ")
    _assert_exact_mapping(prepared)


def test_protected_span_is_not_changed_by_backend_or_override():
    prepared = prepare_text(
        "2 and ART",
        language="en-US",
        protected_spans=(ProtectedSpan(0, 1, "literal number"), (6, 9)),
        overrides=(SpeechOverride("ART", "A R T"),),
    )

    assert prepared.source_text[0] == prepared.spoken_text[0] == "2"
    assert prepared.source_text[6:9] == prepared.spoken_text[6:9] == "ART"
    assert any(issue.code == "override.protected_overlap" for issue in prepared.issues)
    _assert_exact_mapping(prepared)


def test_occurrence_override_precedes_unit_and_global_scopes():
    overrides = (
        SpeechOverride("ART", "global"),
        SpeechOverride("ART", "unit", scope=OverrideScope("unit", unit_id="u")),
        SpeechOverride(
            "ART",
            "occurrence",
            scope=OverrideScope("occurrence", unit_id="u", source_start=0, source_end=3),
        ),
    )
    prepared = prepare_text("ART", language="en-US", unit_id="u", overrides=overrides)

    assert prepared.spoken_text == "occurrence"
    assert len(prepared.changes) == 1
    assert prepared.changes[0].stages == ("override",)
    _assert_exact_mapping(prepared)


def test_explicit_override_merges_with_backend_mapping():
    prepared = prepare_text(
        "2 kg and ART",
        language="en-US",
        unit_id="u",
        overrides=(SpeechOverride("ART", "A R T"),),
    )

    assert prepared.spoken_text == "two kilograms and A R T"
    assert len(prepared.changes) == 2
    assert prepared.changes[0].provenance["origin"] == "spokenform"
    assert prepared.changes[1].provenance["origin"] == "override"
    _assert_exact_mapping(prepared)
    assert prepared.changes[1].language is None


def test_equal_priority_conflicting_overrides_fail():
    with pytest.raises(OverrideConflictError):
        prepare_text(
            "ART",
            language="en-US",
            overrides=(SpeechOverride("ART", "first"), SpeechOverride("ART", "second")),
        )


def test_lower_priority_overlapping_override_is_skipped_with_issue():
    prepared = prepare_text(
        "ART",
        language="en-US",
        unit_id="u",
        overrides=(
            SpeechOverride("ART", "global", match="literal"),
            SpeechOverride("AR", "unit", match="literal", scope=OverrideScope("unit", "u")),
        ),
    )

    assert prepared.spoken_text == "unitT"
    assert any(issue.code == "override.lower_priority_overlap" for issue in prepared.issues)
    _assert_exact_mapping(prepared)


def test_occurrence_scope_must_exactly_match_surface():
    override = SpeechOverride(
        "XYZ",
        "spoken",
        scope=OverrideScope("occurrence", "u", 0, 3),
    )
    with pytest.raises(InvalidUnitError, match="exactly match"):
        prepare_text("ART", language="en-US", unit_id="u", overrides=(override,))


def test_inconsistent_backend_mapping_fails_closed(monkeypatch):
    broken = SimpleNamespace(
        spoken_text="wrong",
        source_replacements=(
            SimpleNamespace(
                source_start=0,
                source_end=3,
                output_start=0,
                output_end=5,
                source="ART",
                replacement="A R T",
                stages=("test",),
            ),
        ),
        warnings=(),
        offset_map=OffsetMap.identity(3),
    )
    monkeypatch.setattr(
        "ttsready.preparation.spokenform.prepare_language", lambda *args, **kwargs: broken
    )

    with pytest.raises(MappingError, match="output span"):
        prepare_text("ART", language="en-US")


def test_backend_failure_is_reported_as_preparation_error(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("backend failure")

    monkeypatch.setattr("ttsready.preparation.spokenform.prepare_language", fail)
    with pytest.raises(PreparationError, match="backend failure"):
        prepare_text("text", language="en-US", strict=True)


def test_change_id_does_not_depend_on_override_replacement():
    first = prepare_text("ART", language="en-US", overrides=(SpeechOverride("ART", "one"),))
    second = prepare_text("ART", language="en-US", overrides=(SpeechOverride("ART", "two"),))

    assert first.changes[0].id == second.changes[0].id


def test_prepare_text_accepts_and_forwards_linguistic_tokens(monkeypatch):
    observed = {}

    def backend(text, **kwargs):
        observed.update(kwargs)
        return SimpleNamespace(
            spoken_text=text,
            source_replacements=(),
            warnings=(),
            offset_map=OffsetMap.identity(len(text)),
        )

    monkeypatch.setattr("ttsready.preparation.spokenform.prepare_language", backend)
    prepare_text(
        "cats",
        language="en-US",
        linguistic_tokens=(LinguisticToken(0, 4, text="cats", pos="NOUN"),),
    )

    assert len(observed["annotations"]) == 1
    assert isinstance(observed["annotations"][0], TokenAnnotation)
    assert observed["annotations"][0].pos == "NOUN"


def _prepare_id_through_all_apis(text, *, linguistic_tokens=(), protected_spans=()):
    profile = PreparationProfile()
    prepared_text = prepare_text(
        text,
        language="en-US",
        profile=profile,
        linguistic_tokens=linguistic_tokens,
        protected_spans=protected_spans,
    )
    prepared_run = prepare_run(
        text,
        language="en-US",
        profile=profile,
        linguistic_tokens=linguistic_tokens,
        protected_spans=protected_spans,
    )
    prepared_units = prepare_units(
        (
            TextUnit(
                "id-parity",
                text,
                "en-US",
                linguistic_tokens=linguistic_tokens,
                protected_spans=protected_spans,
            ),
        ),
        profile=profile,
    )
    return prepared_text, prepared_run, prepared_units.units[0]


@pytest.mark.parametrize(
    ("pos", "tag"),
    ((None, None), ("NOUN", "NN"), ("PROPN", "NNP")),
)
def test_id_pronunciation_matches_across_preparation_apis(pos, tag):
    text = (
        "Please show me your ID. Bring your I.D. card. The IDs are valid. "
        "The ID’s owner left. The ID's owner left. The id and ego. The ID123 remains."
    )
    linguistic_tokens = ()
    if pos is not None:
        start = text.index("ID.")
        linguistic_tokens = (
            LinguisticToken(start, start + 2, text="ID", pos=pos, tag=tag, lemma="id"),
        )

    prepared = _prepare_id_through_all_apis(text, linguistic_tokens=linguistic_tokens)
    expected = (
        "Please show me your I D. Bring your I D card. The I Ds are valid. "
        "The I D’s owner left. The I D's owner left. The id and ego. The ID123 remains."
    )
    assert [item.spoken_text for item in prepared] == [expected] * 3

    signatures = []
    for item in prepared:
        _assert_exact_mapping(item)
        id_change = next(change for change in item.changes if change.source == "ID")
        assert id_change.replacement == "I D"
        assert id_change.rule == "abbr:I.D."
        assert id_change.provenance["origin"] == "spokenform"
        assert id_change.provenance["language"] == "en-US"
        signatures.append(
            tuple(
                (
                    change.source_start,
                    change.source_end,
                    change.source,
                    change.replacement,
                    change.rule,
                )
                for change in item.changes
            )
        )
    assert signatures[0] == signatures[1] == signatures[2]

    second_pass = _prepare_id_through_all_apis(prepared[0].spoken_text)
    assert [item.spoken_text for item in second_pass] == [expected] * 3


def test_id_pronunciation_preserves_protected_spans_and_existing_boundaries():
    protected_text = "Show ID but keep ID."
    protected_start = protected_text.rindex("ID")
    protected = (ProtectedSpan(protected_start, protected_start + 2),)
    protected_results = _prepare_id_through_all_apis(
        protected_text,
        protected_spans=protected,
    )
    assert [item.spoken_text for item in protected_results] == ["Show I D but keep ID."] * 3
    for item in protected_results:
        _assert_exact_mapping(item)

    boundary_results = _prepare_id_through_all_apis("id, ID123, NASA WORLD, and B-E.")
    assert boundary_results[0].spoken_text == boundary_results[1].spoken_text
    assert boundary_results[1].spoken_text == boundary_results[2].spoken_text
    assert "id" in boundary_results[0].spoken_text
    assert "ID123" in boundary_results[0].spoken_text
    assert "NASA WORLD" in boundary_results[0].spoken_text
    for item in boundary_results:
        _assert_exact_mapping(item)


def test_supported_explicit_id_and_art_overrides_remain_provider_neutral():
    text = "ID and ART."
    overrides = (
        SpeechOverride("ID", "I D"),
        SpeechOverride("ART", "art"),
    )
    profile = PreparationProfile()
    prepared_text = prepare_text(
        text,
        language="en-US",
        profile=profile,
        overrides=overrides,
    )
    prepared_units = prepare_units(
        (TextUnit("override-parity", text, "en-US"),),
        profile=profile,
        overrides=overrides,
    ).units[0]

    for item in (prepared_text, prepared_units):
        assert item.spoken_text == "I D and art."
        assert {change.source for change in item.changes} == {"ID", "ART"}
        assert all(change.kind == "override" for change in item.changes)
        assert all(change.provenance["origin"] == "override" for change in item.changes)
        _assert_exact_mapping(item)
