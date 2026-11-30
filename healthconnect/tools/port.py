#!/usr/bin/env python3
"""One-shot: Pixel Watch TCX / Health Connect export -> Venu-2S FIT files (-> optional upload).

Examples:
  # Import TCX exports (e.g. from Pixel Watch 5 / Fitbit / Health Connect):
  port.py lift_exercise_tcx_file.tcx Walk_exercise_tcx_file.tcx --templates templates --out out
  port.py lift_exercise_tcx_file.tcx Walk_exercise_tcx_file.tcx --templates templates --out out --upload

  # Import a Health Connect SQLite export ("Health Connect.zip"):
  port.py "Health Connect.zip" --templates templates --since 2026-11-20 --out out

--templates is a folder of real FITs (or Garmin "Export Original" .zip files)
from your watch. One walk and one strength file is enough; the walk one is used
for every GPS/"moving" sport, the strength one for everything indoors.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fitlib import read_fit  # noqa: E402
from mappings import SPORTS  # noqa: E402
import hc_export_reader as hc  # noqa: E402
import tcx_reader as tcx  # noqa: E402
from build_fit import build  # noqa: E402


def _collect_template_fits(path: str, tmp_dir: str) -> list[str]:
    paths: list[str] = []
    if os.path.isdir(path):
        candidates = sorted(glob.glob(os.path.join(path, "**", "*"), recursive=True))
    else:
        candidates = [path]
    for p in candidates:
        if not os.path.isfile(p):
            continue
        low = p.lower()
        if low.endswith(".fit"):
            paths.append(p)
        elif low.endswith(".zip") and zipfile.is_zipfile(p):
            with zipfile.ZipFile(p) as z:
                for name in z.namelist():
                    if name.lower().endswith(".fit"):
                        dst = os.path.join(tmp_dir, os.path.basename(name))
                        with z.open(name) as src, open(dst, "wb") as out:
                            out.write(src.read())
                        paths.append(dst)
    return paths


def pick_templates(folder_or_file: str, tmp_dir: str) -> tuple[str, str]:
    moving = strength = None
    for p in _collect_template_fits(folder_or_file, tmp_dir):
        try:
            f = read_fit(p)
        except Exception:
            continue
        s = f.by_num(18)
        if not s:
            continue
        if f.by_num(19) and any(m.fields.get(0) is not None for m in f.by_num(20)):
            moving = moving or p
        elif f.by_num(225):
            strength = strength or p
    if not (moving or strength):
        raise SystemExit(f"no usable watch FITs (or Garmin Export Original .zip files) in {folder_or_file}")
    return moving or strength, strength or moving


def _expand_inputs(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            for f in sorted(glob.glob(os.path.join(p, "**", "*"), recursive=True)):
                if os.path.isfile(f) and f.lower().endswith((".tcx", ".zip", ".db", ".json")):
                    out.append(f)
        else:
            out.append(p)
    return out


def _load_sessions(path: str, since_s: float, sport_override: str | None) -> list[dict]:
    low = path.lower()
    if low.endswith(".tcx"):
        ss = tcx.read_tcx(path, sport_override=sport_override)
        return [s for s in ss if s["start"] >= since_s]
    if low.endswith(".json"):
        data = json.load(open(path))
        ss = data if isinstance(data, list) else [data]
        if sport_override:
            for s in ss:
                s["sport"] = sport_override
        return [s for s in ss if s["start"] >= since_s]
    # Health Connect export (.zip containing .db, or raw .db)
    con = hc.open_db(path)
    since_ms = since_s * 1000.0
    out = []
    for s in hc.sessions(con):
        if s["start_time"] < since_ms or s.get("package") in hc.DEFAULT_EXCLUDE:
            continue
        sess = hc.build_session(con, s, hc.DEFAULT_EXCLUDE)
        if sport_override:
            sess["sport"] = sport_override
        out.append(sess)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("inputs", nargs="+",
                    help="one or more .tcx files, Health Connect .zip/.db exports, session .json files, or folders")
    ap.add_argument("--templates", required=True,
                    help="folder (or file) with real watch FITs or Garmin Export Original .zip files")
    ap.add_argument("--sport", choices=sorted(SPORTS),
                    help="override sport (useful if a TCX has Sport=Other and an ambiguous filename)")
    ap.add_argument("--since", help="only include activities on/after YYYY-MM-DD (UTC)")
    ap.add_argument("--out", default="out", help="output directory for generated .fit and .json files")
    ap.add_argument("--upload", action="store_true", help="upload generated FITs via upload.py")
    ap.add_argument("--dry-run", action="store_true", help="pass --dry-run to upload.py")
    ap.add_argument("--force", action="store_true", help="pass --force to upload.py (upload even if overlapping)")
    a = ap.parse_args()

    since_s = 0.0
    if a.since:
        since_s = datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc).timestamp()

    with tempfile.TemporaryDirectory(prefix="hc-templates-") as tmp_dir:
        t_moving, t_strength = pick_templates(a.templates, tmp_dir)
        print(f"templates: moving={os.path.basename(t_moving)} strength={os.path.basename(t_strength)}")
        os.makedirs(a.out, exist_ok=True)
        fits: list[str] = []
        for inp in _expand_inputs(a.inputs):
            for sess in _load_sessions(inp, since_s, a.sport):
                is_moving = SPORTS[sess["sport"]]["moving"]
                tpl = t_moving if is_moving else t_strength
                alt = t_strength if is_moving else t_moving
                src_tag = (sess.get("source") or {}).get("format", "hc")
                base = os.path.join(a.out, f"{src_tag}_{int(sess['start'])}_{sess['sport']}")
                with open(base + ".json", "w") as fh:
                    json.dump(sess, fh, indent=1)
                info = build(sess, tpl, base + ".fit", tiz_template_path=alt)
                fits.append(base + ".fit")
                pkg = (sess.get("source") or {}).get("package") or (sess.get("source") or {}).get("device") or "?"
                print(f"{base}.fit  {info['records']} s, {info['distance_m']} m, {info['hr_samples']} HR, "
                      f"{info['sets']} sets  ({sess['sport']}, from {pkg})")

    if not fits:
        print("no matching activities found")
        return

    if a.upload:
        cmd = [sys.executable, os.path.join(HERE, "upload.py")]
        if a.dry_run:
            cmd.append("--dry-run")
        if a.force:
            cmd.append("--force")
        cmd.extend(fits)
        raise SystemExit(subprocess.call(cmd))


if __name__ == "__main__":
    main()
