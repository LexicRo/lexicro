# `/analyze` — Romanian morphological analysis

Given Romanian text, returns for every token **in context**: its lemma, part of
speech, and morphological features.

The distinction that matters is *in context*. A dictionary can tell you that
*sare* is either the noun **sare** ("salt") or the third-person present of
**sări** ("to jump"). It cannot tell you which one you are looking at.
`/analyze` can, because a language model resolves the reading from the sentence
and the dictionary then supplies the lemma:

- *Pune **sare** în mâncare.* → `sare`, NOUN
- *Pisica **sare** pe masă.* → `sări`, VERB

---

## Quick start

```bash
curl -X POST https://api.lexicro.com/analyze \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: lxr_your_key_here' \
  -d '{"text": "Elevii care s-au înscris nu vor fi afectați."}'
```

```json
{
  "model_version": "phase2-baseline-0.3+nlp0.6.0",
  "truncated": false,
  "sentences": [
    {
      "tokens": [
        {
          "form": "Elevii",
          "lemma": "elev",
          "upos": "NOUN",
          "feats": {
            "Case": "Acc,Nom",
            "Definite": "Def",
            "Gender": "Masc",
            "Number": "Plur"
          },
          "source": "lexicon",
          "confidence": 0.998
        }
      ]
    }
  ]
}
```

---

## Authentication

Pass your key in the `X-API-Key` header. Without one you get an anonymous
allowance of **10 requests/day** per IP address — enough to try the API, not
enough to build on.

Keys look like `lxr_` followed by 43 URL-safe characters. **They are shown once,
at issue time, and are not recoverable** — store yours in a password manager. If
you lose it, we revoke and reissue.

To get a key, [fill in this short form](https://tally.so/r/GxBBbz) — it takes
about a minute. You'll get a confirmation email; click the link in it and your
key is generated instantly and shown once on screen.

Didn't get the email? You can [re-send it](https://api.lexicro.com/keys/resend).

### Rate limits

| tier | requests/day |
|---|---|
| anonymous (per IP) | 10 |
| free (with key) | 1,000 |

Exceeding the limit returns **429**. For keyed requests the message names your
key's prefix (the first 12 characters), so you can quote it in support requests
without sending the key itself; anonymous requests are identified by IP.

---

## Request

```
POST /analyze
Content-Type: application/json
X-API-Key: lxr_...
```

| field | type | notes |
|---|---|---|
| `text` | string | Romanian text, 1–20,000 characters. Sentence splitting is automatic. |

Send UTF-8. Romanian diacritics (`ă â î ș ț`) must survive the round trip — if
they arrive mangled, so will the analysis.

Either spelling of `ș` and `ț` is accepted, and both are analysed identically:
the standard comma-below (`ș` U+0219, `ț` U+021B) or the older cedilla (`ş`
U+015F, `ţ` U+0163) that some keyboards and older text still produce. `form`
returns your text exactly as you sent it. `lemma` and every `candidates[].lemma`
use comma-below.

## Response

| field | notes |
|---|---|
| `model_version` | Identifies the exact weights, lexicon and tagset used, and the release of the analysis engine that reads them, e.g. `phase2-baseline-0.3+nlp0.6.0`: the artefacts' name, then `+nlp` and the engine version. The three artefacts are versioned together as one unit, so pinning this pins all three and the engine, and any change to them is meant to bump it. Every engine release changes the string by construction, even one that changes no output. **For the artefacts, that is a contract we hold ourselves to, not something the service currently verifies:** nothing yet fails a release when the artefacts change and their name does not. If you depend on reproducibility, pin `model_version` and check it on every response. The set of fields present can also grow over time. |
| `truncated` | Whether any sentence exceeded the model's internal length limit. Tokens past the cut are still returned, with `upos: "X"` and no `source`. |
| `sentences[]` | One entry per detected sentence. |
| `sentences[].tokens[]` | One entry per token, in order. |

### Token fields

| field | notes |
|---|---|
| `form` | The token as it appeared in your text. |
| `lemma` | Dictionary base form. |
| `upos` | [Universal POS tag](https://universaldependencies.org/u/pos/). |
| `feats` | [Universal Features](https://universaldependencies.org/u/feat/) — an object, empty for tokens with no morphology. |
| `source` | Where the **lemma** came from. See below. |
| `candidates` | Every reading the lexicon lists for this form, when there's more than one, the chosen one included if the lexicon has it. In no meaningful order. See below. |
| `confidence` | How likely the chosen `upos` + `feats` are to be right, 0 to 1, calibrated. Not about the lemma. See below. |

### The `source` field

This is provenance, not confidence: it tells you which subsystem produced the
**lemma**, nothing about whether that particular lemma is right.

| value | meaning | lemma accuracy, class average |
|---|---|---|
| `lexicon` | Exact dictionary lookup. The word is in a 352,004-form lexicon and its lemma is a fact, not a prediction. | 96.55% |
| `suffix` | Not in the lexicon; resolved by morphological suffix rules derived from that lexicon. | — |
| `model` | Not in the lexicon; predicted by the neural model. Punctuation, numerals, neologisms, proper nouns, foreign words, typos. | 96.60% (combined with `suffix`) |

About 73% of tokens in ordinary text come back as `lexicon`.

**Read the accuracy column as a description of each class, not of any one
token.** It is the accuracy measured across every token that landed in that
class on the RRT test split — a population figure, not a per-token score, and
`/analyze` has no way to tell you where in that population a given token sits.
This matters most for `model`: a full stop and a genuine neologism both come
back as `model`, and the class average blends a token that is trivially always
right (punctuation) with tokens that are genuinely hard (unseen words). The
96.60% says nothing about which kind *this* token was.

**So `source` is not a trust signal, and the table above is not one either —
do not threshold on it.** If you want to know whether a specific word was
*ambiguous*, read `candidates` below. For a per-token figure on the tag (not
the lemma), read `confidence`.

### The `candidates` field

Present on a token **only when the lexicon lists more than one reading** for
that form, and then it is **every** reading the lexicon lists, not only the
ones that were not chosen. Each entry is a `{lemma, upos, feats}` the form
could have been:

```json
{
  "form": "era",
  "lemma": "fi",
  "upos": "AUX",
  "feats": {"Mood": "Ind", "Tense": "Imp", "Number": "Sing", "Person": "3"},
  "source": "lexicon",
  "candidates": [
    {
      "lemma": "eră",
      "upos": "NOUN",
      "feats": {"Case": "Acc,Nom", "Definite": "Def", "Gender": "Fem", "Number": "Sing"}
    },
    {
      "lemma": "fi",
      "upos": "VERB",
      "feats": {"Mood": "Ind", "Number": "Sing", "Person": "3", "Tense": "Imp", "VerbForm": "Fin"}
    }
  ]
}
```

The reading **chosen in context** is the one in the token's own `lemma` / `upos`
/ `feats`. `candidates` is the dictionary's inventory beside it — which is
exactly why this endpoint exists rather than a dictionary lookup.

Look closely and the two don't match: the token's own `upos` is `AUX`, but the
lexicon's entry for the copula, sitting right there in `candidates`, is tagged
`VERB`. That is not a bug in this example — MULTEXT-East doesn't distinguish
auxiliary from main verb the way UD does, so the lexicon has no `AUX` entry for
*fi* to offer. `source` is still `"lexicon"`: the lemma `fi` came from that
`VERB` entry, matched to the model's `AUX` prediction by tag class rather than
by an exact tag match. The lemma is a lexicon fact either way; the tag shown in
`candidates` is just the lexicon's own, in the lexicon's own convention. This is
the concrete case the caveat below is about, not a hypothetical one.

Two things to know before you rely on it:

- **The chosen reading is not guaranteed to appear in `candidates`.** The
  lexicon and the treebank disagree on annotation conventions for about 6% of
  tokens — auxiliary versus main verb, participles as adjectives, determiner
  versus pronoun — so the model legitimately returns readings the lexicon never
  offered. Treat `candidates` as "what the dictionary knows", not as a closed
  set the answer was drawn from.
- **The order of `candidates` carries no meaning.** It is not ranked by
  likelihood, and the position of an entry (the chosen reading's included)
  says nothing about it. Find the chosen reading by comparing `lemma` / `upos`
  / `feats`, never by index.
- **Absence means one of two things, and `source` tells you which.**
  `source: "lexicon"` with no `candidates` means the form is in the lexicon and
  unambiguous. `source: "suffix"` or `"model"` means the form is not in the
  lexicon at all, so there is no inventory to report.

About 35.68% of tokens in running text carry a `candidates` list. That is much
higher than the 4.49% of lexicon *forms* that are lemma-ambiguous, mentioned
below, and the two are not in conflict: ambiguity concentrates in common
words, and `candidates` reports every reading — including a
different part of speech or different features for the same lemma — not only
a different lemma.

---

### The `confidence` field

The model's probability for the tag it chose, `upos` and `feats` together,
**calibrated**: a temperature fitted on the treebank's held-out dev split, so
that tokens reported at 0.9 are right about 90% of the time. On the RRT test
split the expected calibration error is **1.01%**: the gap between reported
confidence and actual accuracy, averaged over confidence bands.

```json
{"form": "umoarea", "lemma": "umoare", "upos": "ADJ", "source": "lexicon", "confidence": 0.7165}
```

That is the first `umoarea` ("the humour", as in the eye's vitreous humour) in
a sentence from the RRT test split: *"Când acidul este descompus, umoarea
vitroasă își schimbă consistența […] în umoarea vitroasă."* The model tags it
as an adjective and gets it wrong. The second `umoarea`, rightly a noun, comes
back at 0.9608, and the other 27 tokens between 0.98 and 0.999. Confidence flags
the wrong answer as the most doubtful in the sentence. It does not correct it.
The lemma, `umoare`, is right both times: confidence is about the tag.

Three things it is not:

- **Not about the lemma.** A lemma follows from the tag and the dictionary; where
  it came from is `source`. A confident tag with `source: "model"` can still carry
  a wrong lemma for an unknown word.
- **Not comparable across `model_version`s.** The temperature is refitted with
  every model. Thresholds you tune on one version need checking on the next.
- **Absent on truncated tokens**, which nothing analysed (see `truncated`).

Most tokens in ordinary text come back above 0.95. A low value is the useful
signal: the model was choosing between readings, which `candidates` usually
shows.

## Worked example: why context matters

```json
{"text": "Pune sare în mâncare."}
```

`sare` → lemma **`sare`**, `NOUN` — the substance.

```json
{"text": "Pisica sare pe masă."}
```

`sare` → lemma **`sări`**, `VERB` — the action.

Same four letters, two different lemmas. No lexicon can choose between them;
the choice depends on the sentence. This is the whole reason the endpoint
exists rather than a dictionary lookup.

Forms like this are not rare: **15,822 of the lexicon's 352,004 forms (4.49%)
are lemma-ambiguous** — the correct lemma genuinely depends on the reading,
which is exactly what the model resolves before the dictionary is consulted.

Romanian clitics are handled too: `s-au` is split into `s-` and `au`, and each
is analysed separately — matching the convention used by Romanian treebanks.

---

## Accuracy

Measured on the UD Romanian RRT test split (16,311 tokens), model
`phase2-baseline-0.3`, trained on UD Romanian RRT train plus 140 LexicRo-written,
native-speaker-checked sentences (and LexicRo's two gold corrections):

| metric | gold tokenisation | raw text |
|---|---|---|
| UPOS accuracy | 98.22% | 97.89% |
| Morphological features (F1) | 98.55% | — |
| Lemma accuracy | 96.56% | 96.35% |
| All three correct | 94.32% | 94.23% |

Sliced by dictionary coverage (gold tokenisation):

| | tokens | UPOS | lemma |
|---|---|---|---|
| in lexicon | 11,898 | 98.33% | 96.55% |
| out of lexicon | 4,413 | 97.92% | 96.60% |

`confidence` is calibrated to 1.01% expected calibration error on the same split.

The 140 sentences target two readings RRT train lacks: `era` as the noun *eră*
("era") and `mai` as the month. On a separate 60-sentence probe, held out from
training, the model reads the noun `era` right in 20 of 20 sentences and the
month `mai` in 13 of 15 (the model before them: 12 of 20 and 6 of 15). Its
figures on RRT test move by 0.05 points or less.

Two honest caveats:

**Gold tokenisation is the standard convention** for Universal Dependencies
results, which is what makes that column comparable to published work. The
**raw text** column is what you get: the API splits sentences and words itself,
and a word it cuts differently from the treebank counts as wrong however it is
tagged (tokens aligned by character span, as in the CoNLL 2018 shared task;
99.64% of tokens match). Both columns use the treebank's sentence boundaries.

**RRT's lemmas and XPOS are automatically produced**, per the treebank's own
metadata; UPOS and features are converted with corrections. Lemma accuracy is
therefore agreement with an automatic annotation. This is the standard Romanian
benchmark, but it is not a hand-verified ceiling.

---

## Limitations

Worth knowing before you build on it:

- **This is a tagger, not a parser.** No dependency relations, no syntax tree.
- **Sentence splitting is rule-based** and will occasionally mis-split on
  unusual abbreviations. If you already have sentence boundaries, send one
  sentence per request for exact control.
- **The model never abstains.** Given a typo or an invented word it returns a
  plausible analysis rather than an error. `source` tells you when a lemma was
  predicted rather than looked up, `candidates` shows what it was choosing
  between when the word was ambiguous, and a low `confidence` shows when the
  choice was close.
- **Very long sentences are truncated.** If a single sentence exceeds the
  model's internal limit, the response carries `"truncated": true`. Tokens past
  the cut are still returned — so your token count matches your input — but with
  `upos: "X"` and **no `source` key**, because nothing analysed them. Send
  shorter sentences if you hit this.
- **Rare readings of common words can still lose to the frequent one.** In
  *"Mi-a făcut un dar frumos"* ("I was given a lovely gift") `dar` comes back as
  the conjunction "but", and in *"Magazinul este închis luni"* ("the shop is
  closed on Monday") `luni` as *lună*, "months". Targeted training sentences
  fixed this for `era` the noun and the month `mai` in context, measured on a
  60-sentence held-out probe (see Accuracy); other words are not yet covered.
- **Standard Romanian only.** Dialectal and heavily informal text is outside
  what the training data covers.
- **20,000 character limit** per request; longer text returns **413**.

---

## Errors

| status | meaning |
|---|---|
| 401 | Malformed, revoked, or inactive API key. A *missing* key is not an error — you fall back to the anonymous tier. |
| 413 | Text exceeds 20,000 characters. |
| 422 | Malformed request body. |
| 429 | Daily rate limit exceeded — the anonymous per-IP allowance, or your key's daily limit. |

---

## Attribution

Built on openly licensed resources — the MULTEXT-East Romanian lexicon and the
UD Romanian RRT treebank, both CC BY-SA 4.0, and Romanian BERT — plus 140
training sentences written by LexicRo, also CC BY-SA 4.0. Full citations in
[ATTRIBUTION.md](https://api.lexicro.com/attribution).
