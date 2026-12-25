"""``Accept-Encoding``: RFC 9110 §12.5.3 parsing and negotiation (private)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from ._repeated import RepeatedChoice


def accepted_codings(values: Iterable[str]) -> dict[str, float]:
    """The weights in ``Accept-Encoding`` values by lower-cased coding; a malformed weight counts as ``0``."""
    weights: dict[str, float] = {}
    for item in ",".join(values).split(","):
        coding, *params = (part.strip().lower() for part in item.split(";"))
        weight = 1.0
        for param in params:
            name, _, value = param.partition("=")
            if name.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        weights[coding] = weight
    if "x-gzip" in weights:  # RFC 9110 §8.4.1.3: the same coding under its old name
        weights.setdefault("gzip", weights["x-gzip"])
    return weights


def choose_coding(weights: Mapping[str, float], offers: Sequence[str]) -> str | None:
    """The offered coding with the highest weight, or ``None`` to send the body as it is.

    ``*`` stands for every coding the client does not name. Equal weights go to the
    earlier offer. ``None`` means that nothing offered is acceptable, or that the client
    names ``identity`` with a higher weight.
    """
    best: str | None = None
    best_weight = 0.0
    for coding in offers:
        weight = weights.get(coding, weights.get("*", 0.0))
        if weight > best_weight:
            best, best_weight = coding, weight
    return best if best_weight >= weights.get("identity", 0.0) else None


#: :func:`choose_coding` for an ``Accept-Encoding`` header; repeated ones are parsed once.
negotiate_coding = RepeatedChoice(lambda header, offers: choose_coding(accepted_codings((header,)), offers))
