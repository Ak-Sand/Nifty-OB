"""Turn CPR structure + stage into strip-facing market insight."""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _fmt_px(px: Any) -> str:
    n = _num(px)
    if n <= 0:
        return "—"
    if n >= 1000:
        return f"{n:.0f}"
    return f"{n:.1f}"


def _stage_thesis(stage: str, bias: str, path: str, event_level: str) -> str:
    stage_u = (stage or "").upper()
    bias_u = (bias or "").upper()
    path_u = (path or "").upper()
    ev = event_level or "level"

    if stage_u == "SWEEP_REVERSAL" and bias_u == "CE":
        return f"Sweep/reclaim at {ev} — bullish bounce watch"
    if stage_u == "SWEEP_REVERSAL" and bias_u == "PE":
        return f"Sweep/reject at {ev} — bearish fade watch"
    if stage_u == "CONTINUE_TREND" and bias_u == "PE":
        return f"Breakdown hold below {ev} — PE continuation"
    if stage_u == "CONTINUE_TREND" and bias_u == "CE":
        return f"Breakout hold above {ev} — CE continuation"
    if stage_u == "RANGE_EDGE" and bias_u == "CE":
        return f"Range support at {ev} — CE mean-revert"
    if stage_u == "RANGE_EDGE" and bias_u == "PE":
        return f"Range resist at {ev} — PE mean-revert"
    if stage_u == "WATCH_BREAK":
        return f"Break of {ev} printing — wait confirmation"
    if stage_u == "SCAN_LEVEL":
        return f"Scanning near {ev}"
    if stage_u in ("NO_TRADE", "IDLE"):
        if path_u:
            return f"No trade bias yet · path {path_u.lower()}"
        return "No clear CPR side — stand by"
    return (stage or "Setup").replace("_", " ").title()


def build_insight(
    *,
    spot: float,
    cpr_rules: Optional[Dict[str, Any]] = None,
    side: str = "",
    timing: str = "",
    playbook: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Packet for UI strip: headline, bullets, chips, structure."""
    cpr = cpr_rules or {}
    pb = playbook or {}
    spot = _num(spot)
    structure = dict(cpr.get("structure") or {})
    stage = str(cpr.get("stage") or "")
    bias = str(cpr.get("bias") or side or pb.get("side") or "")
    path = str(cpr.get("path") or (cpr.get("confirm") or {}).get("reclaim_or_reject") or "")
    event_level = str(cpr.get("event_level") or pb.get("event_level") or "")
    event_price = cpr.get("event_price")
    location = str(cpr.get("location") or "")
    evidence = [str(x) for x in (cpr.get("evidence") or []) if x][:4]

    broken = list(structure.get("supports_broken") or [])
    holding = list(structure.get("holding_supports") or [])
    oi_sup = structure.get("oi_support") or cpr.get("oi_support")
    oi_res = structure.get("oi_resist") or cpr.get("oi_resist")
    pdl = structure.get("pdl")
    wl = structure.get("wl")
    pdl_dist = structure.get("pdl_dist")
    wl_dist = structure.get("wl_dist")

    pb_name = str(pb.get("playbook") or "")
    mode = str(pb.get("mode") or "")
    quality = str((pb.get("break_quality") or {}).get("quality") or "")

    if pb_name == "BREAK_CAPTURE" and mode == "PREBREAK":
        lvl = ((pb.get("coil") or {}).get("level") or {}).get("name") or event_level or "level"
        arm_side = str(pb.get("side") or bias or side or "").upper()
        headline = f"Pre-break coil into {lvl} — arm {arm_side or 'side'} for expansion"
    elif pb_name == "BREAK_CAPTURE" and mode == "IMPULSE":
        headline = f"Break capture · {quality or 'checking'} at {event_level or 'level'}"
    elif pb_name == "FAILED_RECLAIM":
        headline = f"Failed reclaim playbook at {event_level or 'level'}"
    elif pb_name == "SWEEP_WATCH":
        headline = f"Sweep / absorption at {event_level or 'level'} — do not chase"
    else:
        headline = _stage_thesis(stage, bias, path, event_level)
    if event_price and event_level and "Pre-break" not in headline:
        headline = f"{headline} ({_fmt_px(event_price)})"

    bullets: List[str] = []
    chips: List[Dict[str, str]] = []

    if pb_name:
        chips.append({"label": pb.get("playbook_label") or pb_name, "tone": "path"})
    if quality:
        chips.append({
            "label": f"Break {quality}",
            "tone": "broke" if quality == "SWEEP" else ("oi" if quality == "EXPANSION" else "warn"),
        })
    if mode:
        chips.append({"label": mode, "tone": "loc"})

    if location:
        chips.append({"label": location.replace("_", " "), "tone": "loc"})

    if broken:
        names = ", ".join(f"{b['name']}" for b in broken[:3])
        bullets.append(f"Broke supports: {names}")
        chips.append({"label": f"Broke {broken[0]['name']}" + (f"+{len(broken)-1}" if len(broken) > 1 else ""), "tone": "broke"})

    if holding:
        h0 = holding[0]
        bullets.append(f"Holding near {h0['name']} {_fmt_px(h0['price'])}")
        chips.append({"label": f"At {h0['name']} {_fmt_px(h0['price'])}", "tone": "hold"})

    if isinstance(oi_sup, dict) and oi_sup.get("strike"):
        dist = oi_sup.get("dist")
        at = oi_sup.get("at")
        tag = "AT" if at else (f"{_num(dist):+.0f}" if dist is not None else "")
        bullets.append(f"OI support {_fmt_px(oi_sup.get('strike'))}" + (f" ({tag})" if tag else ""))
        chips.append({
            "label": f"OI {_fmt_px(oi_sup.get('strike'))}" + (" holding" if at else ""),
            "tone": "oi" if at else "neutral",
        })

    if isinstance(oi_res, dict) and oi_res.get("strike"):
        chips.append({"label": f"OI res {_fmt_px(oi_res.get('strike'))}", "tone": "neutral"})

    if pdl:
        rel = "below" if (pdl_dist is not None and pdl_dist < 0) else ("near" if pdl_dist is not None and abs(pdl_dist) < max(12, spot * 0.0008) else "above")
        bullets.append(f"PDL {_fmt_px(pdl)} ({rel}, {pdl_dist:+.0f} pts)" if pdl_dist is not None else f"PDL {_fmt_px(pdl)}")
        chips.append({"label": f"PDL {_fmt_px(pdl)}", "tone": "broke" if rel == "below" else "neutral"})

    if wl:
        rel = "below" if (wl_dist is not None and wl_dist < 0) else ("near" if wl_dist is not None and abs(wl_dist) < max(20, spot * 0.001) else "above")
        bullets.append(f"Week low {_fmt_px(wl)} ({rel}, {wl_dist:+.0f} pts)" if wl_dist is not None else f"Week low {_fmt_px(wl)}")
        chips.append({"label": f"WL {_fmt_px(wl)}", "tone": "warn" if rel in ("below", "near") else "neutral"})

    if path:
        chips.append({"label": f"Path {path}", "tone": "path"})

    if pb.get("arm_reason"):
        bullets.insert(0, str(pb.get("arm_reason")))
    for ar in list(pb.get("abort_reasons") or [])[:2]:
        if ar and ar not in bullets:
            bullets.append(f"Abort: {ar}")

    for ev in evidence[:2]:
        if ev and ev not in bullets:
            bullets.append(ev)

    decision_hint = ""
    timing_u = (timing or "").upper()
    side_u = (side or bias or "").upper()
    if timing_u == "ABORT":
        decision_hint = (pb.get("abort_reasons") or ["Stand down — conflict / sweep"])[0]
    elif pb_name == "BREAK_CAPTURE" and mode == "PREBREAK":
        decision_hint = f"Do not chase yet — wait {side_u or 'side'} expansion breach of coil level"
    elif pb_name == "BREAK_CAPTURE" and mode == "IMPULSE" and not pb.get("enter_ok"):
        decision_hint = "Impulse only if expansion quality + tape agree — else skip"
    elif pb_name == "SWEEP_WATCH":
        decision_hint = "Sweep/absorption — do NOT chase breakdown; bounce watch only"
    elif timing_u == "ENTER" and side_u in ("CE", "PE"):
        decision_hint = f"{pb.get('playbook_label') or 'Trigger'} — {side_u} with agreement"
    elif timing_u == "ARMED" and side_u in ("CE", "PE"):
        decision_hint = f"Armed {side_u} · {mode or 'wait trigger'}"
    elif stage.upper() == "WATCH_BREAK":
        decision_hint = "Break printing — classify expansion vs sweep before entry"
    elif not side_u or side_u == "NO_TRADE":
        decision_hint = "Map levels; no entry side yet"
    else:
        decision_hint = f"Bias {side_u} · watch confirmation"

    return {
        "headline": headline.strip(),
        "bullets": bullets[:6],
        "chips": chips[:10],
        "decision_hint": decision_hint,
        "structure": structure,
        "event_level": event_level or None,
        "event_price": event_price,
        "path": path or None,
        "location": location or None,
        "stage": stage or None,
        "spot": round(spot, 2) if spot else None,
        "playbook": pb_name or None,
        "playbook_mode": mode or None,
        "break_quality": quality or None,
    }
