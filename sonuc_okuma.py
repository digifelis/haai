def effective_result(rec):
    """(result_dict, kurtarildi_mi). Ust duzeyde gecerli outcome varsa onu, yoksa son finish adimindakini dondurur."""
    res = rec.get("result") or {}
    if res.get("outcome") not in (None, "", "unknown"):
        return res, False
    for h in reversed(rec.get("history") or []):
        act = h.get("action") if isinstance(h, dict) else None
        if isinstance(act, dict) and act.get("type") == "finish":
            nested = act.get("result")
            if isinstance(nested, dict) and nested.get("outcome") not in (None, "", "unknown"):
                return nested, True
            break
    return res, False
