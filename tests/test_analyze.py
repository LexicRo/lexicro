"""/analyze response-contract tests (ADR-0022).

The real Analyzer loads a ~500MB model, so these swap in a fake. They test the
CONTRACT -- which keys appear when -- not the linguistics.
"""

import pytest

from lexicro_nlp.analyzer import Analysis, Token

import app.routers.analyze as analyze_mod


class FakeAnalyzer:
    model_version = "test-0.0"

    def __init__(self, analysis):
        self._analysis = analysis

    def analyze(self, text):
        return self._analysis


@pytest.fixture
def fake(monkeypatch):
    def install(analysis):
        monkeypatch.setattr(
            analyze_mod, "get_analyzer", lambda: FakeAnalyzer(analysis)
        )
    return install


def test_unambiguous_token_has_source_and_no_candidates(fake, client):
    fake(Analysis(sentences=[[Token("casă", "casă", "NOUN", {"Number": "Sing"}, "lexicon")]]))
    r = client.post("/analyze", json={"text": "casă"})
    assert r.status_code == 200
    tok = r.json()["sentences"][0]["tokens"][0]
    assert tok["source"] == "lexicon"
    assert tok.get("candidates") is None


def test_ambiguous_token_carries_candidates(fake, client):
    cands = [
        {"lemma": "fi", "upos": "AUX", "feats": {"Tense": "Imp"}},
        {"lemma": "eră", "upos": "NOUN", "feats": {"Number": "Sing"}},
    ]
    fake(Analysis(sentences=[[Token("era", "fi", "AUX", {"Tense": "Imp"}, "lexicon", cands)]]))
    r = client.post("/analyze", json={"text": "era"})
    tok = r.json()["sentences"][0]["tokens"][0]
    assert len(tok["candidates"]) == 2
    assert {c["lemma"] for c in tok["candidates"]} == {"fi", "eră"}
    # the chosen reading still lives in the token body itself
    assert tok["lemma"] == "fi"


def test_fourth_source_value_fails_loudly(fake, client):
    """ADR-0022 / finding 2: `source` is Literal["lexicon", "suffix", "model"].

    A bogus fourth value must never reach a client -- it should fail response
    validation rather than being serialised and published, which is exactly
    the failure mode this ADR exists to close off.
    """
    fake(Analysis(sentences=[[Token("x", "x", "X", {}, "bogus")]]))
    # Observed behaviour: TokenOut(**t.to_dict()) inside the handler raises
    # pydantic's own ValidationError before FastAPI's response-model layer
    # even runs -- so the failure is a raw pydantic_core.ValidationError,
    # not a wrapped fastapi.exceptions.ResponseValidationError. Either way
    # the point holds: the bogus value never reaches serialisation.
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="source"):
        client.post("/analyze", json={"text": "x"})


def test_truncated_token_omits_source_key(fake, client):
    fake(Analysis(sentences=[[Token("cuvântul", "cuvântul", "X", {})]], truncated=True))
    r = client.post("/analyze", json={"text": "cuvântul"})
    body = r.json()
    assert body["truncated"] is True
    tok = body["sentences"][0]["tokens"][0]
    # ADR-0022: the key is ABSENT, not null. Without
    # response_model_exclude_none=True this is '"source": null' and the
    # published guide would be wrong.
    assert "source" not in tok
    assert tok["upos"] == "X"


def test_truncated_defaults_false(fake, client):
    fake(Analysis(sentences=[[Token("casă", "casă", "NOUN", {}, "lexicon")]]))
    r = client.post("/analyze", json={"text": "casă"})
    assert r.json()["truncated"] is False


def test_openapi_documents_all_three_source_values(client):
    schema = client.get("/openapi.json").json()
    desc = schema["components"]["schemas"]["TokenOut"]["properties"]["source"]["description"]
    for value in ("lexicon", "suffix", "model"):
        assert value in desc
    assert "truncated" not in desc


def test_openapi_exposes_candidates(client):
    schema = client.get("/openapi.json").json()
    assert "candidates" in schema["components"]["schemas"]["TokenOut"]["properties"]
    assert "CandidateOut" in schema["components"]["schemas"]


# ---- confidence (ADR-0033) -------------------------------------------------

def test_token_carries_its_confidence(fake, client):
    fake(Analysis(sentences=[[Token("casă", "casă", "NOUN", {}, "lexicon", None, 0.9731)]]))
    tok = client.post("/analyze", json={"text": "casă"}).json()["sentences"][0]["tokens"][0]
    assert tok["confidence"] == 0.9731


def test_token_without_confidence_omits_the_key(fake, client):
    # A truncated token, or an export with no fitted temperature.
    fake(Analysis(sentences=[[Token("x", "x", "X", {})]], truncated=True))
    tok = client.post("/analyze", json={"text": "x"}).json()["sentences"][0]["tokens"][0]
    assert "confidence" not in tok


def test_openapi_documents_confidence_as_a_probability_of_the_tag(client):
    schema = client.get("/openapi.json").json()
    prop = schema["components"]["schemas"]["TokenOut"]["properties"]["confidence"]
    assert prop["anyOf"][0]["minimum"] == 0 and prop["anyOf"][0]["maximum"] == 1
    assert "lemma" in prop["description"] and "calibrat" in prop["description"]
