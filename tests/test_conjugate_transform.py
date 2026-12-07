"""Unit tests for the pure verbecc-to-contract transformation."""

import json
import logging

import pytest
from verbecc import CompleteConjugator

from app.services.conjugate_transform import (
    conditional_mood,
    expand,
    imperative_entries,
    normalise,
    notes,
    second_person_known_error,
    strip_pronoun,
    transform,
    ud_feats,
)

logging.getLogger("verbecc").setLevel(logging.ERROR)

_conjugator = CompleteConjugator(lang="ro")


def raw(verb: str) -> dict:
    return json.loads(_conjugator.conjugate(verb).to_json())


def test_normalise_replaces_t_cedilla():
    # U+0163 t-cedilla -> U+021B t-comma-below
    assert normalise("merge\u0163i") == "merge\u021bi"


def test_normalise_replaces_s_cedilla():
    # U+015F s-cedilla -> U+0219 s-comma-below
    assert normalise("g\u0103se\u015fte") == "g\u0103se\u0219te"


def test_normalise_leaves_correct_diacritics_alone():
    assert normalise("g\u0103se\u0219te") == "g\u0103se\u0219te"


def test_normalise_leaves_other_romanian_letters_alone():
    # a-breve, a-circumflex and i-circumflex are unaffected
    assert normalise("c\u00e2nt\u0103 \u00eenainte") == "c\u00e2nt\u0103 \u00eenainte"


def test_ud_feats_maps_person_and_number():
    assert ud_feats({"n": "s", "p": "1"}) == {"Person": "1", "Number": "Sing"}


def test_ud_feats_maps_plural():
    assert ud_feats({"n": "p", "p": "2"}) == {"Person": "2", "Number": "Plur"}


def test_ud_feats_includes_gender_when_present():
    assert ud_feats({"n": "s", "p": "3", "g": "f"}) == {
        "Person": "3",
        "Number": "Sing",
        "Gender": "Fem",
    }


def test_ud_feats_omits_absent_keys_rather_than_nulling_them():
    # gerunziu/participiu/infinitiv entries carry no categories at all, and
    # verbecc's imperative entries carry no person or number either
    assert ud_feats({}) == {}
    assert "Gender" not in ud_feats({"n": "s", "p": "1"})


def test_strip_pronoun_removes_the_prefix():
    assert strip_pronoun("eu merg", "eu") == "merg"
    assert strip_pronoun("el merge", "el") == "merge"


def test_strip_pronoun_keeps_the_rest_of_a_compound_form():
    assert strip_pronoun("eu s\u0103 merg", "eu") == "s\u0103 merg"
    assert strip_pronoun("eu voi merge", "eu") == "voi merge"


def test_strip_pronoun_leaves_forms_that_do_not_carry_one():
    # the negative imperative is "nu merge" with pr "el" -- the pronoun is
    # recorded but is not a prefix, so nothing may be stripped
    assert strip_pronoun("nu merge", "el") == "nu merge"
    # the affirmative imperative likewise
    assert strip_pronoun("merge", "tu") == "merge"


def test_strip_pronoun_handles_a_null_pronoun():
    assert strip_pronoun("mergand", None) == "mergand"


def test_expand_produces_one_entry_for_one_form():
    assert expand({"c": ["eu merg"], "n": "s", "p": "1", "pr": "eu"}) == [
        {
            "form": "merg",
            "pronoun": "eu",
            "feats": {"Person": "1", "Number": "Sing"},
            "source": "verbecc",
        }
    ]


def test_expand_produces_one_entry_per_form_when_verbecc_gives_two():
    # a avea, indicativ prezent 3sg: both forms are correct Romanian
    result = expand(
        {"c": ["el a", "el are"], "g": "m", "n": "s", "p": "3", "pr": "el"}
    )
    assert [e["form"] for e in result] == ["a", "are"]
    # identical feats on both -- neither form is ranked
    assert result[0]["feats"] == result[1]["feats"]
    assert result[0]["feats"] == {"Person": "3", "Number": "Sing", "Gender": "Masc"}
    # but not the same dict -- mutating one must not corrupt the other
    assert result[0]["feats"] is not result[1]["feats"]


def test_expand_normalises_diacritics_in_the_form():
    result = expand({"c": ["voi merge\u0163i"], "n": "p", "p": "2", "pr": "voi"})
    assert result[0]["form"] == "merge\u021bi"


def test_expand_gives_a_null_pronoun_when_verbecc_reports_none():
    result = expand({"c": ["merg\u00e2nd"]})
    assert result == [
        {"form": "merg\u00e2nd", "pronoun": None, "feats": {}, "source": "verbecc"}
    ]


def test_expand_accepts_an_explicit_source():
    result = expand({"c": ["eu merg"], "n": "s", "p": "1", "pr": "eu"}, source="derived")
    assert result[0]["source"] == "derived"


def _verbecc_shaped_imperative():
    """The 16-entry shape verbecc 2.0.2 actually returns.

    Two forms, each repeated across all eight pronouns, with no person or
    number recorded.
    """
    pronouns = ["eu", "tu", "el", "ea", "noi", "voi", "ei", "ele"]
    entries = []
    for form in ("merge", "merge\u0163i"):
        for pr in pronouns:
            entries.append({"c": [form], "pr": pr})
    return entries


def test_imperative_filters_sixteen_entries_down_to_two():
    result = imperative_entries(_verbecc_shaped_imperative())
    assert len(result) == 2


def test_imperative_assigns_second_person_singular_then_plural():
    result = imperative_entries(_verbecc_shaped_imperative())
    assert result[0]["form"] == "merge"
    assert result[0]["pronoun"] == "tu"
    assert result[0]["feats"] == {"Person": "2", "Number": "Sing"}
    assert result[1]["form"] == "merge\u021bi"
    assert result[1]["pronoun"] == "voi"
    assert result[1]["feats"] == {"Person": "2", "Number": "Plur"}


def test_imperative_drops_the_impossible_pronouns():
    result = imperative_entries(_verbecc_shaped_imperative())
    assert {e["pronoun"] for e in result} == {"tu", "voi"}


def test_imperative_survives_upstream_fixing_the_person_list():
    """The shape verbecc will return once grammar_defines.py:91 is fixed.

    Two entries, correctly typed. A positional filter would return the right
    answer today and silently the wrong one after that upgrade; this asserts
    the filter is not positional.
    """
    fixed = [
        {"c": ["mergi"], "n": "s", "p": "2", "pr": "tu"},
        {"c": ["merge\u0163i"], "n": "p", "p": "2", "pr": "voi"},
    ]
    result = imperative_entries(fixed)
    assert [e["form"] for e in result] == ["mergi", "merge\u021bi"]
    assert result[0]["feats"] == {"Person": "2", "Number": "Sing"}
    assert result[1]["feats"] == {"Person": "2", "Number": "Plur"}


def test_imperative_handles_the_negative_tense_identically():
    pronouns = ["eu", "tu", "el", "ea", "noi", "voi", "ei", "ele"]
    entries = []
    for form in ("nu merge", "nu merge\u0163i"):
        for pr in pronouns:
            entries.append({"c": [form], "pr": pr})
    result = imperative_entries(entries)
    # "nu" is not a pronoun and must survive the split intact
    assert [e["form"] for e in result] == ["nu merge", "nu merge\u021bi"]


def test_imperative_typed_branch_is_not_positional():
    """Ordering comes from each entry's own `n`, not from input position.

    Feeding the typed shape plural-first must still come back singular
    first. Deriving the slot from input order rather than from `n` would
    fail this.
    """
    reversed_order = [
        {"c": ["merge\u0163i"], "n": "p", "p": "2", "pr": "voi"},
        {"c": ["mergi"], "n": "s", "p": "2", "pr": "tu"},
    ]
    result = imperative_entries(reversed_order)
    assert [e["form"] for e in result] == ["mergi", "merge\u021bi"]
    assert result[0]["feats"] == {"Person": "2", "Number": "Sing"}
    assert result[1]["feats"] == {"Person": "2", "Number": "Plur"}


def test_imperative_typed_branch_drops_entries_with_unrecognised_number():
    """A typed entry with a missing/unexpected `n` must not be mislabelled.

    verbecc never sets `p` on today's Romanian imperative entries, so this
    input is degenerate against the live install -- but it is exactly the
    shape "upstream ships `p` but omits `n`" would take, which is the case
    the typed branch exists for. The entry with no recognisable `n` is
    dropped rather than guessed into a slot; only the plural entry survives.
    """
    degenerate = [
        {"c": ["mergi"], "p": "2", "pr": "tu"},
        {"c": ["merge\u0163i"], "n": "p", "p": "2", "pr": "voi"},
    ]
    result = imperative_entries(degenerate)
    assert [e["form"] for e in result] == ["merge\u021bi"]
    assert result[0]["pronoun"] == "voi"
    assert result[0]["feats"] == {"Person": "2", "Number": "Plur"}


def test_conditional_prezent_is_auxiliary_plus_infinitive():
    mood = conditional_mood("merge", "mers")
    forms = [e["form"] for e in mood["prezent"]]
    assert forms == [
        "a\u0219 merge",
        "ai merge",
        "ar merge",
        "ar merge",
        "am merge",
        "a\u021bi merge",
        "ar merge",
        "ar merge",
    ]


def test_conditional_perfect_is_auxiliary_plus_fi_plus_participle():
    mood = conditional_mood("merge", "mers")
    assert mood["perfect"][0]["form"] == "a\u0219 fi mers"
    assert mood["perfect"][5]["form"] == "a\u021bi fi mers"


def test_conditional_pronouns_match_the_indicative_set():
    mood = conditional_mood("merge", "mers")
    assert [e["pronoun"] for e in mood["prezent"]] == [
        "eu", "tu", "el", "ea", "noi", "voi", "ei", "ele",
    ]


def test_conditional_carries_gendered_third_person_feats():
    mood = conditional_mood("merge", "mers")
    assert mood["prezent"][2]["feats"] == {
        "Person": "3", "Number": "Sing", "Gender": "Masc",
    }
    assert mood["prezent"][3]["feats"] == {
        "Person": "3", "Number": "Sing", "Gender": "Fem",
    }
    assert mood["prezent"][0]["feats"] == {"Person": "1", "Number": "Sing"}


def test_conditional_forms_are_all_marked_derived():
    mood = conditional_mood("merge", "mers")
    assert all(e["source"] == "derived" for e in mood["prezent"])
    assert all(e["source"] == "derived" for e in mood["perfect"])


def test_conditional_of_a_fi_is_not_special_cased():
    mood = conditional_mood("fi", "fost")
    assert mood["prezent"][0]["form"] == "a\u0219 fi"
    assert mood["perfect"][0]["form"] == "a\u0219 fi fost"


def test_conditional_normalises_its_inputs():
    mood = conditional_mood("min\u0163i", "min\u0163it")
    assert mood["prezent"][0]["form"] == "a\u0219 min\u021bi"
    assert mood["perfect"][0]["form"] == "a\u0219 fi min\u021bit"


def test_conditional_feats_do_not_share_identity_between_prezent_and_perfect():
    mood = conditional_mood("merge", "mers")
    for i in range(len(mood["prezent"])):
        assert mood["prezent"][i]["feats"] is not mood["perfect"][i]["feats"]


# --- OQ-021: impersonal verbs -------------------------------------------
# verbecc marks a person that does not exist with the literal "-", and does so
# for 267 of 6,864 Romanian verbs. `a ninge` has only a third-person singular:
# every other slot of its indicative is "-". Synthesising all eight conditional
# persons regardless produced "a\u0219 ninge" -- "I would snow".


def _indicative_of(*absent_pronouns: str) -> list[dict]:
    """A transformed indicativ.prezent with the named pronouns marked absent."""
    return [
        {
            "form": "-" if pronoun in absent_pronouns else "ninge",
            "pronoun": pronoun,
            "feats": {},
            "source": "verbecc",
        }
        for pronoun in ("eu", "tu", "el", "ea", "noi", "voi", "ei", "ele")
    ]


def test_conditional_mirrors_a_person_the_indicative_marks_absent():
    mood = conditional_mood(
        "ninge", "nins", _indicative_of("eu", "tu", "noi", "voi", "ei", "ele")
    )
    assert [e["form"] for e in mood["prezent"]] == [
        "-",
        "-",
        "ar ninge",
        "ar ninge",
        "-",
        "-",
        "-",
        "-",
    ]


def test_transform_mirrors_absent_persons_into_the_conditional_of_ninge():
    result = transform(raw("ninge"), "a ninge")
    conditional = result["moods"]["condi\u021bional"]["prezent"]
    by_pronoun = {e["pronoun"]: e["form"] for e in conditional}
    assert by_pronoun["eu"] == "-"
    assert by_pronoun["ei"] == "-"
    assert by_pronoun["el"] == "ar ninge"


def test_transform_mirrors_absent_persons_into_the_conditional_perfect_too():
    result = transform(raw("ninge"), "a ninge")
    perfect = result["moods"]["condi\u021bional"]["perfect"]
    by_pronoun = {e["pronoun"]: e["form"] for e in perfect}
    assert by_pronoun["eu"] == "-"
    assert by_pronoun["el"] == "ar fi nins"


def test_transform_leaves_a_fully_personal_verb_with_all_eight_conditionals():
    result = transform(raw("merge"), "a merge")
    conditional = result["moods"]["condi\u021bional"]["prezent"]
    assert [e["form"] for e in conditional] == [
        "a\u0219 merge",
        "ai merge",
        "ar merge",
        "ar merge",
        "am merge",
        "a\u021bi merge",
        "ar merge",
        "ar merge",
    ]


def test_notes_are_general_first_then_specific():
    result = notes()
    assert result[0]["scope"] == "all"
    assert result[1]["scope"] == "imperativ"


def test_notes_carry_stable_codes():
    codes = [n["code"] for n in notes()]
    assert codes == ["upstream_unverified", "imperative_known_errors"]


def test_the_general_note_names_a_defect_outside_the_imperative():
    # ADR-0026: an imperative-only caveat implicitly certifies the other seven
    # moods, and the min\u021bi indicative proved that certification false. If
    # this assertion is ever "simplified" away, read the ADR before doing it.
    #
    # 2.0.3 fixed both defects the note names, so it now cites them as history
    # rather than as live errors. That is permitted, and required to be
    # explicit, by ADR-0026 Amendment 1 -- read it before changing this. The
    # short version: the citation proves the caveat is not boilerplate, and a
    # fixed defect proves that as well as a live one, because both were found
    # by spot check rather than by audit. Dropping the naming leaves the note
    # asserting only that we are unsure, which the ADR rejects.
    general = notes()[0]["message"]
    assert "min\u021bi" in general
    assert "indicative" in general.lower()


def test_notes_are_a_fresh_list_each_call():
    # a caller mutating the response must not corrupt the module constant
    first = notes()
    first.append({"scope": "bogus", "code": "x", "message": "y"})
    assert len(notes()) == 2
    # the list being fresh is not enough on its own: `return list(_NOTES)`
    # would pass the assertion above while still handing out the SAME dict
    # objects held in _NOTES, letting a caller corrupt the constant with
    # `notes()[0]["message"] = "x"`. The dicts must be fresh too.
    assert notes()[0] is not notes()[0]


def test_note_text_uses_comma_below_diacritics_only():
    for note in notes():
        assert "\u015f" not in note["message"]
        assert "\u0163" not in note["message"]


def test_transform_echoes_the_input_verbatim():
    result = transform(raw("merge"), "a merge")
    assert result["input"] == "a merge"


def test_transform_reports_template_provenance_for_a_known_verb():
    result = transform(raw("merge"), "merge")
    assert result["verb"]["provenance"] == "template"
    assert result["verb"]["infinitive"] == "merge"
    assert result["verb"]["template"] == "concu:rge"


def test_transform_reports_predicted_provenance_for_an_invented_verb():
    result = transform(raw("xyzzyti"), "xyzzyti")
    assert result["verb"]["provenance"] == "predicted"


def test_transform_uses_ud_vocabulary_not_single_letters():
    result = transform(raw("merge"), "merge")
    first = result["moods"]["indicativ"]["prezent"][0]
    assert first == {
        "form": "merg",
        "pronoun": "eu",
        "feats": {"Person": "1", "Number": "Sing"},
        "source": "verbecc",
    }


def test_transform_includes_the_synthesised_conditional():
    result = transform(raw("merge"), "merge")
    prezent = result["moods"]["condi\u021bional"]["prezent"]
    assert prezent[0]["form"] == "a\u0219 merge"
    assert prezent[0]["source"] == "derived"
    assert result["moods"]["condi\u021bional"]["perfect"][0]["form"] == "a\u0219 fi mers"


def test_transform_filters_both_imperative_tenses():
    result = transform(raw("merge"), "merge")
    assert len(result["moods"]["imperativ"]["imperativ"]) == 2
    assert len(result["moods"]["imperativ"]["negativ"]) == 2


def test_transform_serves_the_clean_infinitive_for_the_face_family():
    """verbecc's `infinitiv` mood for `a face` is a corrupted Spanish string.

    conjugations-ro.xml:7180 holds "udrir;odrir" in the contraf:ace template.
    `verb.infinitive` is intact, so that is what the mood serves -- still
    verbecc's own value for the same datum, hence source "verbecc".
    """
    for verb in ("face", "desface", "reface"):
        result = transform(raw(verb), verb)
        serialised = json.dumps(result, ensure_ascii=False)
        assert "fudrir" not in serialised, f"{verb} leaked the corrupt template"
        assert result["moods"]["infinitiv"]["afirmativ"][0]["form"] == verb
        assert result["moods"]["infinitiv"]["afirmativ"][0]["source"] == "verbecc"


def test_transform_does_not_derive_the_conditional_from_the_corrupt_infinitive():
    result = transform(raw("face"), "face")
    assert result["moods"]["condi\u021bional"]["prezent"][0]["form"] == "a\u0219 face"


def test_transform_gives_a_null_pronoun_to_moods_that_take_none():
    result = transform(raw("merge"), "merge")
    for mood, tense in (
        ("infinitiv", "afirmativ"),
        ("gerunziu", "gerunziu"),
        ("participiu", "participiu"),
    ):
        entry = result["moods"][mood][tense][0]
        assert entry["pronoun"] is None
        assert entry["feats"] == {}


def test_transform_emits_no_legacy_cedilla_anywhere():
    for verb in ("merge", "min\u021bi", "face", "g\u0103si"):
        result = transform(raw(verb), verb)
        # verb.template is an upstream identifier, not Romanian prose, and is
        # deliberately passed through with verbecc's spelling. Drop it before
        # asserting on everything else.
        result["verb"]["template"] = ""
        body = json.dumps(result, ensure_ascii=False)
        assert "\u015f" not in body, f"s-cedilla leaked for {verb}"
        assert "\u0163" not in body, f"t-cedilla leaked for {verb}"


def test_transform_keeps_the_template_identifier_verbatim():
    # dezmi:n\u0163i is verbecc's name for the template. Normalising it would
    # produce a string that matches no verbecc template.
    result = transform(raw("min\u021bi"), "min\u021bi")
    assert result["verb"]["template"] == "dezmi:n\u0163i"


def test_transform_attaches_the_notes():
    result = transform(raw("merge"), "merge")
    assert [n["code"] for n in result["notes"]] == [
        "upstream_unverified",
        "imperative_known_errors",
    ]


def test_transform_drops_verbecc_internals():
    result = transform(raw("merge"), "merge")
    assert "lang" not in result["verb"]
    assert "stem" not in result["verb"]
    assert "translation_en" not in result["verb"]
    assert "predicted" not in result["verb"]


def test_transform_keeps_both_forms_of_avea_in_the_present():
    result = transform(raw("avea"), "avea")
    third_sing = [
        e
        for e in result["moods"]["indicativ"]["prezent"]
        if e["pronoun"] == "el"
    ]
    assert [e["form"] for e in third_sing] == ["a", "are"]


def test_transform_derives_the_negative_imperative_2sg_for_the_face_family():
    """The `contraf:ace` template is corrupted in two places, not one: the
    `infinitiv` mood and `imperativ.negativ` 2sg both come out as
    "fudrir;odrir" (see the task-8 report). Romanian's negative imperative
    2sg is invariantly "nu" + infinitive for every verb, so it is composed
    the same way the `infinitiv` mood is served, and marked "derived" per
    the ruling -- matching `conditional_mood`'s provenance for the same
    auxiliary/particle-plus-infinitive shape.

    2pl is untouched: verbecc's own value for this family is correct, and
    the ruling scopes the fix to 2sg only.
    """
    for verb in ("face", "desface", "reface"):
        result = transform(raw(verb), verb)
        negativ = result["moods"]["imperativ"]["negativ"]
        second_person_singular = [e for e in negativ if e["pronoun"] == "tu"][0]
        second_person_plural = [e for e in negativ if e["pronoun"] == "voi"][0]
        assert second_person_singular["form"] == f"nu {verb}"
        assert second_person_singular["source"] == "derived"
        assert second_person_plural["source"] == "verbecc"


def test_transform_derives_the_negative_imperative_2sg_for_further_corrupted_verbs():
    """`a avea` and `a vrea` carry the same two-site corruption pattern as
    `a face`, via different broken templates: verbecc's raw
    imperativ.negativ 2sg gives "nu aai" for avea and "nu eni" for vrea --
    neither is a Romanian word. Composed from verb.infinitive instead, same
    fix and provenance as the face family.

    2pl is a separate, still-open defect for these two verbs specifically
    (verbecc's 2pl value is *also* wrong here, unlike the face family) --
    see the task-8 report. It is deliberately not touched by this test or
    by the fix; the ruling scopes the fix to 2sg only.
    """
    for verb, forbidden in (("avea", "aai"), ("vrea", "eni")):
        result = transform(raw(verb), verb)
        second_person_singular = [
            e
            for e in result["moods"]["imperativ"]["negativ"]
            if e["pronoun"] == "tu"
        ][0]
        assert forbidden not in second_person_singular["form"]
        assert second_person_singular["form"] == f"nu {verb}"
        assert second_person_singular["source"] == "derived"


def test_transform_leaves_the_affirmative_imperative_untouched_for_a_wrong_verb():
    """The disclosure rule is deliberately asymmetric: the negative
    imperative 2sg is composed from the paradigm, but the affirmative
    imperative is passed through uncorrected, wrong and all. This is exactly
    the kind of asymmetry a later "tidy-up" would erase without a test
    pinning it.

    Until 2026-08-27 the vehicle was `a avea`, whose affirmative 2sg was the
    non-word "aai". verbecc 2.0.3 fixed that template, so the test moved to
    `a merge` -- verbecc#50, still open -- which serves "merge" where correct
    Romanian is "mergi". Wrong rather than gibberish, but wrong in the same
    way for this rule's purposes: LexicRo must not silently fix it.

    If verbecc#50 closes, this test needs a new vehicle, not a new assertion.
    Pick whatever affirmative imperative is wrong at that point; if none is,
    say so here and pin the pass-through with a correct verb instead.
    """
    result = transform(raw("merge"), "merge")
    affirmativ = result["moods"]["imperativ"]["imperativ"]
    second_person_singular = [e for e in affirmativ if e["pronoun"] == "tu"][0]
    assert second_person_singular["form"] == "merge"
    assert second_person_singular["source"] == "verbecc"


def test_transform_composes_the_negative_imperative_2sg_only_where_intended():
    """The sweep a single-verb assertion cannot provide: proof the
    composition is correctly SCOPED, not merely that it fires somewhere.

    Three verbs, three different intended outcomes:

    - merge: a normal personal verb whose data is already intact. The
      composed 2sg must be byte-identical to what verbecc itself returns
      for that entry -- composing must not change a form that needed no
      fixing.
    - ninge: impersonal, has no imperative. verbecc marks every person with
      the "-" sentinel, and composition must leave it alone rather than
      fabricate "nu ninge" for a verb that has no imperative at all.
    - face: a template that was corrupted ("nu fudrir;odrir") until verbecc
      2.0.3 corrected it. Composition must yield "nu face",
      `source: "derived"` -- which it now does by agreeing with verbecc
      rather than by overriding it. The assertion is unchanged on purpose:
      the rule's output must not depend on which of those two it was.
    """
    merge_raw = raw("merge")
    merge_expected_form = next(
        entry["c"][0]
        for entry in merge_raw["moods"]["imperativ"]["negativ"]
        if entry.get("pr") == "tu"
    )
    merge_result = transform(merge_raw, "merge")
    merge_2sg = next(
        e
        for e in merge_result["moods"]["imperativ"]["negativ"]
        if e["pronoun"] == "tu"
    )
    assert merge_2sg["form"] == merge_expected_form
    assert merge_2sg["source"] == "derived"

    ninge_result = transform(raw("ninge"), "ninge")
    ninge_2sg = next(
        e
        for e in ninge_result["moods"]["imperativ"]["negativ"]
        if e["pronoun"] == "tu"
    )
    assert ninge_2sg["form"] == "-"
    assert ninge_2sg["source"] == "verbecc"

    face_result = transform(raw("face"), "face")
    face_2sg = next(
        e
        for e in face_result["moods"]["imperativ"]["negativ"]
        if e["pronoun"] == "tu"
    )
    assert face_2sg["form"] == "nu face"
    assert face_2sg["source"] == "derived"


from app.services.verbecc_service import EmptyVerbError, conjugate_verb  # noqa: E402


def test_conjugate_verb_rejects_empty_input_before_calling_verbecc():
    with pytest.raises(EmptyVerbError):
        conjugate_verb("")


def test_conjugate_verb_rejects_whitespace_and_a_bare_prefix():
    with pytest.raises(EmptyVerbError):
        conjugate_verb("   ")
    with pytest.raises(EmptyVerbError):
        conjugate_verb("a ")


def test_conjugate_verb_still_raises_plain_value_error_for_an_unknown_verb():
    with pytest.raises(ValueError) as excinfo:
        conjugate_verb("asdfgh")
    assert not isinstance(excinfo.value, EmptyVerbError)


def test_the_imperative_note_names_the_verbs_it_is_about():
    """The note said "a small set of verbs" and then named them in prose.

    A caller that wants to flag the affected forms -- the demo does -- had to
    parse English to find out which. The lemmas are now a field.
    """
    note = [n for n in notes() if n["code"] == "imperative_known_errors"][0]
    assert note["verbs"] == ("merge", "trece", "t\u0103cea")


def test_the_verbs_the_note_names_are_still_actually_wrong():
    """The list is a claim about upstream, and this is what keeps it honest.

    Each named verb is asserted to still show the defect's signature: its 2sg
    imperative is its 3sg indicative present, where a real 2sg belongs. When
    verbecc#50 is fixed for any of them, THIS TEST FAILS -- which is the
    point. Do not "repair" it by trimming the assertion; drop the verb from
    the note, and if the list empties, delete the note.

    Note the signature alone does NOT identify the defect: `a c\u00e2nta` and
    `a g\u0103si` have 2sg imperatives equal to their 3sg present and are
    perfectly correct. That is exactly why the list is enumerated rather than
    computed, here and in any caller.
    """
    note = [n for n in notes() if n["code"] == "imperative_known_errors"][0]
    for verb in note["verbs"]:
        raw_data = raw(verb)
        result = transform(raw_data, verb)
        imperative = [
            e for e in result["moods"]["imperativ"]["imperativ"]
            if e["pronoun"] == "tu"
        ][0]["form"]
        present = [
            e for e in result["moods"]["indicativ"]["prezent"]
            if e["pronoun"] == "el"
        ][0]["form"]
        assert imperative == present, f"{verb} may have been fixed upstream"


def test_a_verb_whose_paradigm_contradicts_itself_gets_a_note():
    """ADR-0029. `a ninge` says no first person in the present and then
    supplies `eu am nins` in the compound tenses. One of the two is wrong.

    Computed per response, never enumerated: there are 267 defective lemmas
    and shipping a list of them would be a second thing to maintain. It also
    self-heals -- when verbecc#53 lands, the compound tenses carry the
    sentinel too, the condition stops holding, and the note stops appearing.
    """
    result = transform(raw("ninge"), "ninge")
    note = [n for n in result["notes"] if n["code"] == "paradigm_contradiction"]
    assert note, "expected a contradiction note for an impersonal verb"
    assert "indicativ/perfect-compus" in note[0]["tenses"]


def test_the_note_does_not_say_which_side_is_wrong():
    """The check that produced ADR-0029 found the set is mixed: `curge` is
    genuinely third-person-only, so its compound is wrong, while `aprova` is
    an ordinary transitive whose PRESENT is wrong -- and its two templates
    cover 146 of the 267.

    So a note asserting the compound forms are unattested would be false for
    most verbs it fires on. It reports the disagreement instead. If this
    assertion is ever "tightened" into a claim, read the ADR first.
    """
    message = [
        n for n in transform(raw("ninge"), "ninge")["notes"]
        if n["code"] == "paradigm_contradiction"
    ][0]["message"]
    lowered = message.lower()
    for forbidden in ("not attested", "incorrect", "is wrong", "does not exist"):
        assert forbidden not in lowered, f"note adjudicates: {forbidden!r}"


def test_an_ordinary_verb_gets_no_contradiction_note():
    for verb in ("merge", "c\u00e2nta"):
        codes = [n["code"] for n in transform(raw(verb), verb)["notes"]]
        assert "paradigm_contradiction" not in codes, verb


def test_the_synthesised_conditional_never_triggers_the_note():
    """OQ-021 made the conditional mirror the indicative present's sentinel,
    so LexicRo's own mood cannot be the thing that contradicts it. If this
    fails, that mirroring has regressed."""
    result = transform(raw("ninge"), "ninge")
    note = [n for n in result["notes"] if n["code"] == "paradigm_contradiction"][0]
    assert not [t for t in note["tenses"] if t.startswith("condi")]


# verbecc#55. The verbs, with the wrong final word verbecc serves for `tu`.
_HYBRID_2SG = {
    "rade": "r\u00e2zi",
    "comanda": "com\u00e2nzi",
    "pasa": "pe\u0219i",
}
_HYBRID_TENSES = (
    "conjunctiv/prezent",
    "indicativ/prezent",
    "indicativ/viitor-1-popular",
)


@pytest.mark.parametrize("verb", sorted(_HYBRID_2SG))
def test_the_second_person_note_is_attached_to_its_three_verbs(verb):
    """verbecc#55. Each of these verbs shares a template with a verb that
    differs only by a diacritic, and gets that verb's 2sg present: `a rade`
    is served `tu r\u00e2zi`, "you laugh". The note names the verb, the
    pronoun, and the tenses where the wrong form actually appears."""
    result = transform(raw(verb), verb)
    note = [
        n for n in result["notes"] if n["code"] == "second_person_known_errors"
    ]
    assert len(note) == 1
    assert note[0]["verbs"] == (verb,)
    assert note[0]["pronouns"] == ("tu",)
    assert note[0]["tenses"] == _HYBRID_TENSES
    assert _HYBRID_2SG[verb] in note[0]["message"]


@pytest.mark.parametrize("verb", ["merge", "ninge", "face"])
def test_other_verbs_do_not_carry_the_second_person_note(verb):
    """Per-verb, not standing: the other 6,800-odd responses are unchanged."""
    codes = [n["code"] for n in transform(raw(verb), verb)["notes"]]
    assert "second_person_known_errors" not in codes


def test_the_second_person_verbs_are_still_actually_wrong():
    """The list is a claim about upstream, and this is what keeps it honest.

    When verbecc#55's patch lands, `a rade` stops being served `tu r\u00e2zi`
    and THIS TEST FAILS -- which is good news, not a regression. Do not
    "repair" the assertion. Drop the verb from `_SECOND_PERSON_KNOWN_ERRORS`,
    and if the table empties, delete the note. (The note itself already stops
    appearing on its own; this test makes sure the code that lists the verbs
    does not outlive the defect.)
    """
    for verb, wrong in _HYBRID_2SG.items():
        present = transform(raw(verb), verb)["moods"]["indicativ"]["prezent"]
        tu = [e for e in present if e["pronoun"] == "tu"][0]["form"]
        assert tu == wrong, f"{verb} may have been fixed upstream (verbecc#55)"


def test_the_second_person_note_heals_itself_when_the_forms_are_fixed():
    """The verbs are enumerated, but the tenses are computed from the
    response. With the wrong word gone -- here, replaced by hand, as the
    upstream patch would -- there is nothing to report and no note."""
    result = transform(raw("rade"), "rade")
    for tenses in result["moods"].values():
        for entries in tenses.values():
            for entry in entries:
                if entry["pronoun"] == "tu":
                    entry["form"] = entry["form"].replace("r\u00e2zi", "razi")
    assert second_person_known_error("rade", result["moods"]) is None


# --- Paradigm order -------------------------------------------------------
#
# verbecc hands its moods and tenses over alphabetically, so the raw JSON put
# `indicativ/prezent` fifth behind four past tenses and `conjunctiv/perfect`
# before `conjunctiv/prezent`. The demo fixed what it renders (lexicro-demo
# e0f3a4c, MOOD_ORDER/TENSE_ORDER); these pin the same order in the API, so
# every consumer -- and anyone reading the raw JSON -- gets it.

_PARADIGM = {
    "indicativ": [
        "prezent", "imperfect", "perfect-compus", "perfect-simplu",
        "mai-mult-ca-perfect", "viitor-1", "viitor-1-popular", "viitor-2",
        "viitor-2-popular",
    ],
    "conjunctiv": ["prezent", "perfect"],
    "condițional": ["prezent", "perfect"],
    "imperativ": ["imperativ", "negativ"],
    "infinitiv": ["afirmativ"],
    "gerunziu": ["gerunziu"],
    "participiu": ["participiu"],
}


@pytest.mark.parametrize("verb", ["merge", "fi", "ninge"])
def test_moods_come_in_paradigm_order(verb):
    assert list(transform(raw(verb), verb)["moods"]) == list(_PARADIGM)


@pytest.mark.parametrize("verb", ["merge", "fi", "ninge"])
def test_tenses_come_in_paradigm_order(verb):
    moods = transform(raw(verb), verb)["moods"]
    assert {mood: list(tenses) for mood, tenses in moods.items()} == _PARADIGM


def test_names_outside_the_paradigm_follow_it_sorted_rather_than_vanishing():
    """An upstream release that adds a mood or tense must not lose it.

    Known names keep paradigm order; anything else comes after them, sorted,
    exactly as the demo's ordering layer already treats it.
    """
    extended = raw("merge")
    extended["moods"]["indicativ"]["zz-nou"] = extended["moods"]["indicativ"]["prezent"]
    extended["moods"]["indicativ"]["aa-nou"] = extended["moods"]["indicativ"]["prezent"]
    extended["moods"]["aa-mod"] = {"prezent": extended["moods"]["indicativ"]["prezent"]}

    moods = transform(extended, "merge")["moods"]

    assert list(moods) == list(_PARADIGM) + ["aa-mod"]
    assert list(moods["indicativ"]) == _PARADIGM["indicativ"] + ["aa-nou", "zz-nou"]
