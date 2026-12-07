"""Thin access layer over verbecc. Shaping lives in conjugate_transform."""

import json
import logging
import unicodedata

from verbecc import CompleteConjugator

logging.getLogger("verbecc").setLevel(logging.ERROR)

_conjugator = CompleteConjugator(lang="ro")

# verbecc#55: real Romanian verbs that verbecc lists but cannot conjugate,
# because each is filed under a template whose ending lacks the verb's
# diacritic (`râde` under `r:ade`). They fail exactly like a non-verb, so
# without this the API told a user who typed `a râde` to "provide the
# infinitive form" -- which they had.
#
# ENUMERATED, and consulted only AFTER verbecc has failed. When upstream fixes
# a verb, it conjugates and this list is simply never reached for it; nothing
# here can stop a verb that works.
_KNOWN_UNCONJUGATABLE = frozenset(
    {"râde", "păsa", "comânda", "dogorî", "horî"}
)


class EmptyVerbError(ValueError):
    """No verb was supplied. Distinct from `not found` -- it is a 400, not 404."""


def conjugate_verb(verb: str) -> dict:
    """The full conjugation table verbecc returns, unshaped.

    Accepts the verb with or without the Romanian infinitive prefix `a`.
    Raises EmptyVerbError for blank input and ValueError when verbecc cannot
    produce a conjugation.
    """
    normalised = verb.strip().lower()
    if normalised.startswith("a "):
        normalised = normalised[2:].strip()
    elif normalised == "a":
        # The bare infinitive particle with nothing after it -- e.g. "a "
        # loses its trailing space to the .strip() above and lands here
        # rather than in the prefix branch. Still no verb was supplied.
        normalised = ""

    if not normalised:
        raise EmptyVerbError(
            "No verb supplied. Provide the infinitive, e.g. 'trezi' or 'a trezi'."
        )

    try:
        return json.loads(_conjugator.conjugate(normalised).to_json())
    except Exception as exc:
        if unicodedata.normalize("NFC", normalised) in _KNOWN_UNCONJUGATABLE:
            raise ValueError(
                f"'{verb}' is a Romanian verb, but the conjugation library "
                f"LexicRo uses cannot currently conjugate it: its data files "
                f"this verb under a pattern whose ending does not match the "
                f"verb's spelling. This has been reported upstream."
            ) from exc
        raise ValueError(
            f"Verb '{verb}' not found. "
            f"Please provide the infinitive form (e.g. 'trezi' or 'a trezi')."
        ) from exc
