from .models import Account, Profile, ScoreReason, Signal, utcnow


def score_signal(signal: Signal, account: Account, profile: Profile) -> Signal:
    value = signal.model_copy(deep=True)
    text = f"{signal.title} {signal.summary}".casefold()
    reasons = []
    base = profile.weights.get(signal.signal_type, 10)
    reasons.append(ScoreReason(rule="signal_type", points=base, detail=signal.signal_type.value))
    hits = sorted({term for term in profile.include_terms if term.casefold() in text})
    reasons.append(
        ScoreReason(
            rule="relevance",
            points=min(20, len(hits) * 5),
            detail=", ".join(hits) or "No configured term matched",
        )
    )
    tags = sorted({t.casefold() for t in account.tags} & {t.casefold() for t in profile.target_tags})
    reasons.append(
        ScoreReason(
            rule="account_fit",
            points=10 if tags else 0,
            detail=", ".join(tags) or "No configured target tag matched",
        )
    )
    # Unknown publication time is not presented as proof of a recent event.
    if signal.occurred_at:
        age = max(0, (utcnow() - signal.occurred_at).total_seconds() / 86400)
        freshness = round(20 * 0.5 ** (age / profile.half_life_days), 2)
        reasons.append(ScoreReason(rule="freshness", points=freshness, detail=f"Event age {age:.1f} days"))
    else:
        reasons.append(
            ScoreReason(
                rule="freshness",
                points=0,
                detail="Event date unknown; first observation is not the event date",
            )
        )
    excluded = sorted({term for term in profile.exclude_terms if term.casefold() in text})
    suppressed = account.suppressed or bool(excluded)
    if suppressed:
        reasons.append(
            ScoreReason(
                rule="suppression",
                points=-sum(r.points for r in reasons),
                detail="Account suppressed"
                if account.suppressed
                else "Excluded terms: " + ", ".join(excluded),
            )
        )
    value.score = max(0, min(100, round(sum(r.points for r in reasons))))
    value.score_reasons, value.suppressed, value.scored_at = reasons, suppressed, utcnow()
    return value
