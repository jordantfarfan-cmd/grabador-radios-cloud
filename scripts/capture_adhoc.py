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


def write_gh_output(key: str, value: str):
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def write_gh_env(key: str, value: str):
    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True, help="ID del trabajo en config/adhoc_schedule.json")
    parser.add_argument("--part", type=int, default=1, choices=[1, 2, 3, 4, 5], help="Número de parte (1 a 5)")
    parser.add_argument("--max-minutes", type=int, default=315, help="Duración máxima en minutos por job")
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

    # Exportar variables para los pasos y jobs posteriores de GitHub Actions
    upload_yt_str = "true" if upload_yt else "false"
    write_gh_env("LOGICAL_DATE", date_str)
    write_gh_env("ADHOC_SLUG", slug)
    write_gh_env("ADHOC_UPLOAD_YT", upload_yt_str)
    write_gh_output("logical_date", date_str)
    write_gh_output("slug", slug)
    write_gh_output("upload_yt", upload_yt_str)

    now_dt = datetime.now(LIMA_TZ)
    print(f"=================================================================")
    print(f" Grabación Ad-Hoc (Parte {args.part}): {show_name} ({slug})")
    print(f" Fecha Perú: {date_str} | {start_hhmm} -> {end_hhmm}")
    print(f" Emisora: {station_key} | URL: {stream_url}")
    print(f" Hora actual Perú: {now_dt.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"=================================================================")

    # Solo la Parte 1 espera hasta la hora de inicio; la Parte 2 arranca de inmediato
    if args.part == 1:
        while True:
            now_dt = datetime.now(LIMA_TZ)
            wait_sec = (start_dt - now_dt).total_seconds()
            if wait_sec <= 1:
                break
            if wait_sec > 3600 * 5:
                print(f"::warning::Faltan {wait_sec/60:.1f} min (>5h). Abortando para no exceder límite de runner.")
                write_gh_output("needs_next", "false")
                write_gh_output("needs_part2", "false")
                sys.exit(0)
            time.sleep(min(30.0, wait_sec))

    now_dt = datetime.now(LIMA_TZ)
    total_remaining_sec = int(max(0, (end_dt - now_dt).total_seconds()))
    if total_remaining_sec < 10:
        print(f"[{show_name}] Tiempo restante menor a 10s ({total_remaining_sec}s), omitiendo Parte {args.part}.")
        write_gh_output("needs_next", "false")
        write_gh_output("needs_part2", "false")
        return

    max_part_sec = max(60, int(args.max_minutes) * 60)
    needs_next = (args.part < 5) and (total_remaining_sec > max_part_sec + 30)
    duration_sec = min(total_remaining_sec, max_part_sec)
    write_gh_output("needs_next", "true" if needs_next else "false")
    write_gh_output("needs_part2", "true" if (args.part == 1 and needs_next) else "false")

    out_dir = os.path.join("captured", f"{slug}__{date_str}__part_{args.part}")
    os.makedirs(out_dir, exist_ok=True)
    meta = {
        "name": show_name,
        "slug": slug,
        "cover": cover_file,
        "date": date_str,
        "part": args.part,
        "adhoc": True,
        "job_id": args.job_id,
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # Determinar slot VPN independiente (A, B, C) para evitar choques si corren varios Ad-Hoc a la vez
    explicit_slot = (job.get("vpn_slot") or "").strip().upper()
    if explicit_slot in ("A", "B", "C"):
        vpn_slot = explicit_slot
    else:
        same_day_vpn_jobs = [
            j for j in data.get("jobs", [])
            if j.get("date") == date_str and j.get("status") != "done"
            and (
                stations_cfg.get((j.get("station") or "CUSTOM").strip(), {}).get("use_vpn", True)
                if (j.get("station") or "CUSTOM").strip() in stations_cfg
                else bool(j.get("use_vpn", True))
            )
        ]
        slot_idx = next((i for i, j in enumerate(same_day_vpn_jobs) if j.get("id") == args.job_id), 0)
        vpn_slot = ("A", "B", "C")[slot_idx % 3]

    vpn_mgr = VpnManager(slot=vpn_slot) if needs_vpn else None
    if needs_vpn:
        print(f"🛡️ [{show_name}] Cuenta VPN asignada: Cuenta {vpn_slot} ({len(vpn_mgr.configs)} nodo(s) disponibles)")

    if needs_next:
        print(f"--> [{show_name}] Tiempo restante {total_remaining_sec/60:.1f} min > {args.max_minutes} min. Al terminar Parte {args.part} encadenará automáticamente Parte {args.part + 1}.")
    print(f"--> [{show_name}] Iniciando captura Parte {args.part} por {duration_sec}s ({duration_sec/60:.1f} min)...")
    target_end_ts = time.time() + duration_sec
    frag_idx = 1
    frag_files = []
    fail_streak = 0

    try:
        while time.time() < target_end_ts - 2:
            rem = int(target_end_ts - time.time())
            if rem <= 2:
                break

            active_proxy = ""
            if needs_vpn and vpn_mgr and vpn_mgr.has_configs():
                active_proxy = vpn_mgr.ensure_healthy() or ""

            use_vpn = needs_vpn and bool(active_proxy)
            env = os.environ.copy()
            if use_vpn:
                env["http_proxy"] = active_proxy
                env["https_proxy"] = active_proxy
            else:
                env.pop("http_proxy", None)
                env.pop("https_proxy", None)

            frag_path = os.path.join(out_dir, f"frag_{frag_idx:03d}.ts")
            cmd = [
                "timeout", "--signal=INT", "--kill-after=10", str(rem + 20),
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-rw_timeout", "15000000",
                "-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            ]
            if use_vpn:
                cmd += ["-http_proxy", active_proxy]
            cmd += [
                "-i", stream_url,
                "-t", str(rem),
                "-vn", "-c:a", "copy",
                "-f", "mpegts",
                frag_path,
            ]

            t0 = time.time()
            subprocess.run(cmd, env=env, check=False)
            elapsed = time.time() - t0

            got_audio = os.path.isfile(frag_path) and os.path.getsize(frag_path) > 4096
            if got_audio:
                frag_files.append(frag_path)
                fail_streak = 0
                print(f"[{show_name}] Fragmento {os.path.basename(frag_path)} OK ({elapsed:.1f}s, {os.path.getsize(frag_path)//1024} KB)")
            else:
                fail_streak += 1
                if os.path.isfile(frag_path):
                    try:
                        os.remove(frag_path)
                    except OSError:
                        pass
                print(f"[{show_name}] Fallo de captura (racha={fail_streak}).")

            if time.time() < target_end_ts - 5:
                if needs_vpn and vpn_mgr and vpn_mgr.has_configs() and (not got_audio or elapsed < 25):
                    vpn_mgr.handle_stream_failure()

            frag_idx += 1
            time.sleep(min(5, max(1, fail_streak)))
    finally:
        if vpn_mgr:
            vpn_mgr.stop()

    if not frag_files:
        print(f"::warning::[{show_name}] No se capturó ningún fragmento válido.")
        return

    part_ts = os.path.join(out_dir, f"part_{args.part}.ts")
    if len(frag_files) == 1:
        os.replace(frag_files[0], part_ts)
    else:
        list_txt = os.path.join(out_dir, "list.txt")
        with open(list_txt, "w", encoding="utf-8") as lf:
            for fp in frag_files:
                lf.write(f"file '{os.path.abspath(fp)}'\n")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "warning", "-f", "concat", "-safe", "0", "-i", list_txt, "-c", "copy", part_ts],
            check=False,
        )
        for fp in frag_files:
            if os.path.exists(fp):
                os.remove(fp)

    size_mb = os.path.getsize(part_ts) / (1024 * 1024) if os.path.exists(part_ts) else 0
    print(f"✅ [{show_name}] Parte {args.part} finalizada ({size_mb:.1f} MB).")


if __name__ == "__main__":
    main()
