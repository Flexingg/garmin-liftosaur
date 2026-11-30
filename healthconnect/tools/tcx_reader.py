#!/usr/bin/env python3
"""Read a TCX activity export (e.g. Pixel Watch / Fitbit / Health Connect)
and emit normalized session JSON for build_fit.py.

Stdlib-only. Handles standard TCX v2 files (including Fitbit/Pixel Watch files
where Activity Sport="Other" and timestamps carry local UTC offsets).

Usage:
  tcx_reader.py activity.tcx
  tcx_reader.py lift.tcx --sport strength -o lift.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mappings import SPORTS  # noqa: E402

TCX_SPORT_MAP = {
    "running": "running",
    "biking": "cycling",
    "cycling": "cycling",
    "walking": "walking",
    "hiking": "hiking",
    "strength": "strength",
    "cardio": "cardio",
}

KEYWORD_SPORT_MAP = [
    ("treadmill", "treadmill"),
    ("walk", "walking"),
    ("hike", "hiking"),
    ("trail", "hiking"),
    ("run", "running"),
    ("jog", "running"),
    ("indoor_bike", "indoor_bike"),
    ("spin", "indoor_bike"),
    ("bike", "cycling"),
    ("cycl", "cycling"),
    ("ride", "cycling"),
    ("lift", "strength"),
    ("strength", "strength"),
    ("weight", "strength"),
    ("gym", "strength"),
    ("hiit", "hiit"),
    ("yoga", "yoga"),
    ("pilates", "pilates"),
    ("elliptical", "elliptical"),
    ("row", "indoor_row"),
    ("stair", "stair"),
    ("cardio", "cardio"),
]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child(el: ET.Element, name: str) -> ET.Element | None:
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _text(el: ET.Element | None, *path: str) -> str | None:
    cur = el
    for part in path:
        if cur is None:
            return None
        cur = _child(cur, part)
    return cur.text.strip() if cur is not None and cur.text else None


def _find_ext_value(tp: ET.Element, names: tuple[str, ...]) -> float | None:
    ext = _child(tp, "Extensions")
    if ext is None:
        return None
    for el in ext.iter():
        if _local(el.tag) in names and el.text:
            try:
                return float(el.text.strip())
            except ValueError:
                pass
    return None


def _parse_iso(s: str) -> tuple[float, int | None]:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    off = int(dt.utcoffset().total_seconds()) if dt.utcoffset() is not None else None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp(), off


def _infer_sport(tcx_sport: str | None, notes: str | None, filename: str,
                 has_route: bool, total_dist_m: float, total_time_s: float) -> str:
    if tcx_sport:
        mapped = TCX_SPORT_MAP.get(tcx_sport.strip().lower())
        if mapped:
            return mapped
    hint = f"{notes or ''} {os.path.basename(filename)}".lower()
    for kw, sp in KEYWORD_SPORT_MAP:
        if kw in hint:
            return sp
    if has_route or total_dist_m > 100.0:
        avg_spd = total_dist_m / total_time_s if total_time_s > 0 else 0.0
        if avg_spd >= 5.5:
            return "cycling"
        if avg_spd >= 2.2:
            return "running"
        return "walking"
    return "strength"


def read_tcx(path: str, sport_override: str | None = None) -> list[dict]:
    if sport_override and sport_override not in SPORTS:
        raise SystemExit(f"unknown sport {sport_override!r}; known: {', '.join(SPORTS)}")
    root = ET.parse(path).getroot()
    acts_el = _child(root, "Activities")
    act_els = _children(acts_el, "Activity") if acts_el is not None else []
    sessions = []

    for act in act_els:
        tcx_sport = act.attrib.get("Sport")
        act_id = _text(act, "Id")
        notes = _text(act, "Notes")
        creator_name = _text(act, "Creator", "Name")

        heart_rate: list[list] = []
        route: list[list] = []
        dist_pts: list[tuple[float, float]] = []
        cad_pts: list[tuple[float, float]] = []
        laps_raw: list[tuple[float, float]] = []
        pauses: list[list[float]] = []

        total_time_s = 0.0
        total_dist_m = 0.0
        total_cal = 0.0
        has_cal = False
        utc_offset_s: int | None = None
        first_start: float | None = None
        last_tp_t: float | None = None
        prev_track_end: float | None = None

        if act_id:
            t_id, off = _parse_iso(act_id)
            first_start = t_id
            if off is not None:
                utc_offset_s = off

        for lap in _children(act, "Lap"):
            lap_start_str = lap.attrib.get("StartTime")
            lap_start = None
            if lap_start_str:
                lap_start, off = _parse_iso(lap_start_str)
                if first_start is None:
                    first_start = lap_start
                if utc_offset_s is None and off is not None:
                    utc_offset_s = off
            lt = _text(lap, "TotalTimeSeconds")
            ld = _text(lap, "DistanceMeters")
            lc = _text(lap, "Calories")
            lap_dur = float(lt) if lt else 0.0
            total_time_s += lap_dur
            if ld:
                total_dist_m += float(ld)
            if lc:
                total_cal += float(lc)
                has_cal = True

            lap_end = (lap_start + lap_dur) if (lap_start is not None and lap_dur > 0) else None
            if lap_start is not None and lap_end is not None:
                if laps_raw and lap_start - laps_raw[-1][1] > 10.0:
                    pauses.append([laps_raw[-1][1], lap_start])
                laps_raw.append((lap_start, lap_end))

            for track in _children(lap, "Track"):
                track_first = None
                track_last = None
                for tp in _children(track, "Trackpoint"):
                    t_str = _text(tp, "Time")
                    if not t_str:
                        continue
                    t, off = _parse_iso(t_str)
                    if utc_offset_s is None and off is not None:
                        utc_offset_s = off
                    if first_start is None:
                        first_start = t
                    if track_first is None:
                        track_first = t
                    track_last = t
                    last_tp_t = t if last_tp_t is None else max(last_tp_t, t)

                    hr_s = _text(tp, "HeartRateBpm", "Value")
                    if hr_s is not None:
                        try:
                            heart_rate.append([t, int(round(float(hr_s)))])
                        except ValueError:
                            pass

                    pos = _child(tp, "Position")
                    if pos is not None:
                        lat_s = _text(pos, "LatitudeDegrees")
                        lon_s = _text(pos, "LongitudeDegrees")
                        if lat_s is not None and lon_s is not None:
                            alt_s = _text(tp, "AltitudeMeters")
                            alt = float(alt_s) if alt_s is not None else None
                            route.append([t, float(lat_s), float(lon_s), alt])

                    d_s = _text(tp, "DistanceMeters")
                    if d_s is not None:
                        try:
                            dist_pts.append((t, float(d_s)))
                        except ValueError:
                            pass

                    cad_s = _text(tp, "Cadence")
                    cad_v = float(cad_s) if cad_s is not None else _find_ext_value(tp, ("RunCadence", "Cadence"))
                    if cad_v is not None and cad_v > 0:
                        cad_pts.append((t, cad_v))

                if prev_track_end is not None and track_first is not None and track_first - prev_track_end > 10.0:
                    pauses.append([prev_track_end, track_first])
                if track_last is not None:
                    prev_track_end = track_last

        if first_start is None:
            continue
        end = first_start + total_time_s if total_time_s > 0 else (last_tp_t or first_start)
        if last_tp_t is not None and last_tp_t > end:
            end = last_tp_t

        # Distance intervals (used by build_fit.py when there is no GPS route)
        distance_iv: list[list[float]] = []
        if not route and len(dist_pts) >= 2:
            for (t0, d0), (t1, d1) in zip(dist_pts, dist_pts[1:]):
                if t1 > t0 and d1 > d0:
                    distance_iv.append([t0, t1, d1 - d0])
        elif not route and total_dist_m > 0 and end > first_start:
            distance_iv.append([first_start, end, total_dist_m])

        # Steps from cadence if present (RunCadence is strides/min -> *2 for steps/min)
        steps_iv: list[list[float]] = []
        if len(cad_pts) >= 2:
            for (t0, c0), (t1, _c1) in zip(cad_pts, cad_pts[1:]):
                dt = t1 - t0
                if 0 < dt <= 15:
                    steps_iv.append([t0, t1, c0 * 2.0 * dt / 60.0])

        sport = sport_override or _infer_sport(tcx_sport, notes, path, bool(route), total_dist_m, end - first_start)
        out = {
            "source": {
                "format": "tcx",
                "package": creator_name or "tcx",
                "device": creator_name or "",
                "tcx_sport": tcx_sport,
                "file": os.path.basename(path),
            },
            "sport": sport,
            "title": notes or os.path.splitext(os.path.basename(path))[0],
            "start": first_start,
            "end": end,
            "utc_offset_s": utc_offset_s if utc_offset_s is not None else 0,
            "heart_rate": heart_rate,
            "route": route,
            "steps": steps_iv,
            "distance": distance_iv,
            "laps": [[a, b] for a, b in laps_raw] if len(laps_raw) > 1 else [],
            "pauses": pauses,
            "sets": [],
        }
        if has_cal:
            out["total_calories_kcal"] = round(total_cal, 1)
        sessions.append(out)

    return sessions


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tcx", help="TCX activity file")
    ap.add_argument("--sport", choices=sorted(SPORTS), help="override sport (useful when TCX says Sport=Other)")
    ap.add_argument("-o", "--out", help="write session JSON to file")
    a = ap.parse_args()
    ss = read_tcx(a.tcx, sport_override=a.sport)
    if not ss:
        raise SystemExit(f"no activities found in {a.tcx}")
    payload = ss[0] if len(ss) == 1 else ss
    js = json.dumps(payload, indent=1)
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(js)
    else:
        print(js)


if __name__ == "__main__":
    main()
