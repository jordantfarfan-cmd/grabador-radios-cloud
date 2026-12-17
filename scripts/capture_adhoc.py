#!/usr/bin/env python3
"""
Orquestador de Captura Ad-Hoc (Fecha y Horario Perú puntual)
- Lee un trabajo puntual desde config/adhoc_schedule.json por --job-id.
- Espera con precisión hasta la hora de inicio en America/Lima.
- Graba usando el mismo motor VPN Failover (wireproxy) + ffmpeg que capture_block.py.
- Deja la salida en captured/<SLUG>__<FECHA>__part_1/ para que finalize_audio.py y
  auto_upload.py funcionen de forma 100% compatible con el Cortador Cloud (Plan B).
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from vpn_manager import VpnManager

LIMA_TZ = ZoneInfo("America/Lima")


def safe_slug(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name).strip("_") or "ADHOC_SHOW"


def parse_lima_dt(date_str: str, hhmm: str) -> datetime:
    y, m, d = map(int, date_str.split("-"))
    hh, mm = map(int, hhmm.split(":"))
    base = datetime(y, m, d, 0, 0, 0, tzinfo=LIMA_TZ)
    return base + timedelta(hours=hh, minutes=mm)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True, help="ID del trabajo en config/adhoc_schedule.json")
    args = parser.parse_args()

    sched_path = os.path.join("config", "adhoc_schedule.json")
    if not os.path.isfile(sched_path):
        print(f"::error::No existe {sched_path}")
        sys.exit(1)

    with open(sched_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    job = next((j for j in data.get("jobs", []) if j.get("id") == args.job_id), None)
    if not job:
        print(f"::error::No se encontró el trabajo ad-hoc con id='{args.job_id}'")
        sys.exit(1)

    with open(os.path.join("config", "stations.json"), "r", encoding="utf-8") as f:
        stations_cfg = json.load(f).get("stations", {})

    show_name = (job.get("name") or "GRABACION ADHOC").strip()
    slug = safe_slug(show_name)
    date_str = job["date"]            # YYYY-MM-DD (Perú)
    start_hhmm = job["start"]         # HH:MM (Perú)
    end_hhmm = job["end"]             # HH:MM (Perú)
    station_key = (job.get("station") or "CUSTOM").strip()
    custom_url = (job.get("stream_url") or "").strip()
    cover_file = (job.get("cover") or "").strip()
    upload_yt = bool(job.get("upload_youtube", True))

    if station_key != "CUSTOM" and station_key in stations_cfg:
        stream_url = stations_cfg[station_key]["stream_url"]
        needs_vpn = stations_cfg[station_key].get("use_vpn", True)
    else:
        stream_url = custom_url
        needs_vpn = bool(job.get("use_vpn", True))

    if not stream_url:
        print(f"::error::No hay stream_url válido para el trabajo '{args.job_id}'")
        sys.exit(1)

    start_dt = parse_lima_dt(date_str, start_hhmm)
    end_dt = parse_lima_dt(date_str, end_hhmm)
    if end_dt <= start_dt:
        # Si la hora de fin es menor o igual que la de inicio, cruza medianoche
        end_dt += timedelta(days=1)

    # Exportar variables para los pasos posteriores de GitHub Actions
    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"LOGICAL_DATE={date_str}\n")
            f.write(f"ADHOC_SLUG={slug}\n")
            f.write(f"ADHOC_UPLOAD_YT={'true' if upload_yt else 'false'}\n")

    now_dt = datetime.now(LIMA_TZ)
    print(f"=================================================================")
    print(f" Grabación Ad-Hoc: {show_name} ({slug})")
    print(f" Fecha Perú: {date_str} | {start_hhmm} -> {end_hhmm}")
    print(f" Emisora: {station_key} | URL: {stream_url}")
    print(f" Hora actual Perú: {now_dt.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"=================================================================")

    # Esperar hasta la hora exacta de inicio
    while True:
        now_dt = datetime.now(LIMA_TZ)
        wait_sec = (start_dt - now_dt).total_seconds()
        if wait_sec <= 1:
            break
        if wait_sec > 3600 * 5:
            print(f"::warning::Faltan {wait_sec/60:.1f} min (>5h). Abortando para no exceder límite de runner.")
            sys.exit(0)
        time.sleep(min(30.0, wait_sec))

    now_dt = datetime.now(LIMA_TZ)
    duration_sec = int(max(0, (end_dt - now_dt).total_seconds()))
    if duration_sec < 10:
        print(f"[{show_name}] Tiempo restante menor a 10s ({duration_sec}s), omitiendo.")
        return

    out_dir = os.path.join("captured", f"{slug}__{date_str}__part_1")
    os.makedirs(out_dir, exist_ok=True)
    meta = {
        "name": show_name,
        "slug": slug,
        "cover": cover_file,
        "date": date_str,
        "part": 1,
        "adhoc": True,
        "job_id": args.job_id,
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    vpn_mgr = None
    if needs_vpn:
        vpn_mgr = VpnManager()
        vpn_mgr.start()

    print(f"--> [{show_name}] Iniciando captura por {duration_sec}s ({duration_sec/60:.1f} min)...")
    target_end_ts = time.time() + duration_sec
    frag_idx = 1
    frag_files = []
    fail_streak = 0

    try:
        while time.time() < target_end_ts - 3:
            rem = int(target_end_ts - time.time())
            if rem < 3:
                break
            frag_path = os.path.join(out_dir, f"frag_{frag_idx:03d}.ts")
            frag_idx += 1

            proxy = vpn_mgr.get_proxy() if vpn_mgr else ""
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "warning",
                "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-rw_timeout", "15000000",
                "-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            ]
            if proxy:
                cmd += ["-http_proxy", proxy]
            cmd += [
                "-i", stream_url,
                "-t", str(rem),
                "-vn", "-c:a", "copy",
                "-f", "mpegts",
                "-y", frag_path,
            ]

            t0 = time.time()
            subprocess.run(cmd, check=False)
            elapsed = time.time() - t0

            if os.path.isfile(frag_path) and os.path.getsize(frag_path) > 4096:
                frag_files.append(frag_path)
                fail_streak = 0
                print(f"[{show_name}] Fragmento {os.path.basename(frag_path)} OK ({elapsed:.1f}s, {os.path.getsize(frag_path)//1024} KB)")
            else:
                fail_streak += 1
                if os.path.isfile(frag_path):
                    os.remove(frag_path)
                print(f"[{show_name}] Fallo de captura (racha={fail_streak}).")
                if vpn_mgr and fail_streak >= 2:
                    vpn_mgr.rotate()
                    fail_streak = 0
                time.sleep(3)
    finally:
        if vpn_mgr:
            vpn_mgr.stop()

    if not frag_files:
        print(f"::warning::[{show_name}] No se capturó ningún fragmento válido.")
    else:
        print(f"✅ [{show_name}] Captura finalizada con {len(frag_files)} fragmento(s).")


if __name__ == "__main__":
    main()
