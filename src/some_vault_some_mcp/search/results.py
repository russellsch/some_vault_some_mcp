"""Fit search hits and coverage to the response budget."""

from ..mcp.responses import fits


def _error(code, message):
    return {"kind": "error", "code": code, "message": message}


def _strip_internal(hit):
    out = {k: v for k, v in hit.items() if not k.startswith("_")}
    if "matches" in out:
        out["matches"] = [{k: v for k, v in m.items() if not k.startswith("_")} for m in out["matches"]]
    return out


def _result_payload(accepted, coverage, truncated):
    out = {}
    if "vault" in coverage:
        out["vault"] = coverage["vault"]
    out["hits"] = accepted
    if truncated:
        out["truncated"] = True
    if coverage.get("partial"):
        out["partial"] = True
    if coverage.get("unavailable"):
        out["unavailable"] = coverage["unavailable"]
    return out


def _slice_text(text: str, length: int, offset: int | None) -> str:
    if offset is None:
        return text[:length]
    left = min(max(0, len(text) - length), max(0, offset - length // 3))
    return text[left:left + length]


def _shrink_field(base, orig_text, offset, min_len, setter, trial_fits):
    if len(orig_text) <= min_len:
        return None
    if not trial_fits(setter(base, _slice_text(orig_text, min_len, offset), True)):
        return None
    lo, hi = min_len, len(orig_text) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if trial_fits(setter(base, _slice_text(orig_text, mid, offset), True)):
            lo = mid
        else:
            hi = mid - 1
    return setter(base, _slice_text(orig_text, lo, offset), True)


def _fit_hit(raw_hit, trial_fits):
    public = _strip_internal(raw_hit)
    if trial_fits(public):
        return public
    for key in ("title", "heading"):
        if key in public:
            public = {k: v for k, v in public.items() if k != key}
            if trial_fits(public):
                return public

    if "matches" in raw_hit:
        total = raw_hit.get("_matching_lines", len(raw_hit["matches"]))
        matches = public["matches"]

        def with_matches(k):
            kept = [dict(m) for m in matches[:k]]
            cand = {k2: v for k2, v in public.items() if k2 not in ("matches", "matching_lines", "revision")}
            if "revision" in public and any("start_byte" in m for m in kept):
                cand["revision"] = public["revision"]
            if k < total:
                cand["matching_lines"] = total
            cand["matches"] = kept
            return cand

        if len(matches) > 1:
            if trial_fits(with_matches(1)):
                lo, hi = 1, len(matches) - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if trial_fits(with_matches(mid)):
                        lo = mid
                    else:
                        hi = mid - 1
                return with_matches(lo)
            public = with_matches(1)

        first_raw = raw_hit["matches"][0]
        orig_text = first_raw["preview"]
        offset = first_raw.get("_hit_offset", 0)
        orig_clipped = bool(first_raw.get("clipped"))

        def set_match(base, text, clipped):
            cand = dict(base)
            m0 = dict(base["matches"][0])
            m0["preview"] = text
            if clipped:
                m0["clipped"] = True
            else:
                m0.pop("clipped", None)
            cand["matches"] = [m0]
            return cand

        if fitted := _shrink_field(public, orig_text, offset, 1, set_match, trial_fits):
            return fitted

        if "revision" in public or "start_byte" in public["matches"][0]:
            no_jump = {k: v for k, v in public.items() if k != "revision"}
            m0 = {k: v for k, v in public["matches"][0].items() if k != "start_byte"}
            no_jump["matches"] = [m0]
            no_jump = set_match(no_jump, orig_text, orig_clipped)
            if trial_fits(no_jump):
                return no_jump
            if fitted := _shrink_field(no_jump, orig_text, offset, 1, set_match, trial_fits):
                return fitted
        return None

    orig_text = raw_hit["snippet"]
    orig_clipped = bool(raw_hit.get("clipped"))

    def set_snippet(base, text, clipped):
        cand = dict(base)
        cand["snippet"] = text
        if clipped:
            cand["clipped"] = True
        else:
            cand.pop("clipped", None)
        return cand

    if fitted := _shrink_field(public, orig_text, None, 1, set_snippet, trial_fits):
        return fitted

    if "start_byte" in public or "revision" in public:
        no_jump = {k: v for k, v in public.items() if k not in ("start_byte", "revision")}
        no_jump = set_snippet(no_jump, orig_text, orig_clipped)
        if trial_fits(no_jump):
            return no_jump
        if fitted := _shrink_field(no_jump, orig_text, None, 1, set_snippet, trial_fits):
            return fitted
    return None


def _bounded(hits, coverage, budget, truncated):
    if not fits(_result_payload([], coverage, truncated or bool(hits)), budget):
        return _error("LIMIT_EXCEEDED", "Search coverage exceeds the response budget.")
    accepted = []
    for i, raw_hit in enumerate(hits):
        reserve_trunc = truncated or i < len(hits) - 1

        def trial_fits(cand):
            return fits(_result_payload(accepted + [cand], coverage, reserve_trunc), budget)

        fitted = _fit_hit(raw_hit, trial_fits)
        if fitted is None:
            truncated = True
            break
        accepted.append(fitted)
    return _result_payload(accepted, coverage, truncated)
