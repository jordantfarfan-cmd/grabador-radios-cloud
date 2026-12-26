#!/usr/bin/env python3
"""
Orquestador de Captura por Ventana Horaria (Plan B)
- Lee config/schedule.json en hora de Lima (America/Lima).
- Espera con precisión al segundo si el cron de GitHub arrancó antes.
- Graba todas las radios activas en paralelo usando 1 solo túnel VPN (wireproxy).
- Soporta división automática en Bloque 1 (hasta 23:20) y Bloque 2 (23:20 a 04:02).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from vpn_manager import VpnManager

LIMA_TZ = ZoneInfo("America/Lima")
UPLOAD_CHECKPOINT_HOURS = (20, 22, 0, 2, 4)  # 8:20 PM, 10:20 PM, 12:20 AM, 2:20 AM, 4:20 AM (Perú)
UPLOAD_CHECKPOINT_MINUTE = 20


def parse_hhmm(hhmm: str) -> int:
    """Convierte HH:MM (incluyendo 26:00 o 28:00) a minutos desde las 00:00 del día lógico."""
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def get_logical_now():
    """Día lógico de programación empieza a las 05:00 AM (igual que main.js)."""
    now = datetime.now(LIMA_TZ)
    logical_date = now.date()
    minutes_since_midnight = now.hour * 60 + now.minute + (now.second / 60.0)
    if now.hour < 5:
        logical_date = logical_date - timedelta(days=1)
        minutes_since_midnight += 1440
    # Python weekday(): Mon=0..Sun=6 -> JS getDay(): Sun=0, Mon=1..Sat=6
    js_day = (logical_date.weekday() + 1) % 7
    return now, logical_date, js_day, minutes_since_midnight


def safe_slug(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name).strip("_")


def upload_finished_night_show(entry: dict, covers_base_url: str, slot_idx: int) -> bool:
    """Une part_1 (de part1_cache/) + part_2 y sube a YouTube en Privado en el checkpoint."""
    has_token = any(os.environ.get(f"YT_TOKEN_{i}", "").strip() for i in range(1, 11))
    if not has_token:
        return False

    from media_utils import download_cover, format_date_es, get_default_youtube_metadata, mux_mp4, probe_duration

    show_name = entry["name"]
    slug = entry["slug"]
    date_str = entry["date"]
    cover_file = entry["cover"]
    part2_ts = entry["part_ts"]
    out_dir = entry["out_dir"]

    if not os.path.isfile(part2_ts) or os.path.getsize(part2_ts) < 10_000:
        return False

    work_dir = os.path.join("work_checkpoint", slug)
    os.makedirs(work_dir, exist_ok=True)
    part1_ts = os.path.join("part1_cache", f"{slug}__{date_str}__part_1", "part_1.ts")
    combined_ts = os.path.join(work_dir, "combined.ts")
    cover_path = os.path.join(work_dir, "cover.png")
    mp4_path = os.path.join(work_dir, "raw_upload.mp4")
    raw_id_dir = os.path.join("raw_videos", slug)
    raw_id_file = os.path.join(raw_id_dir, "video_id.txt")
    upload_script = os.path.join(SCRIPT_DIR, "upload_youtube.py")

    try:
        date_label = format_date_es(date_str)
        print(f"\n⏰ [Checkpoint Noche] Preparando subida temprana de '{show_name}' ({date_label})...")

        if os.path.isfile(part1_ts) and os.path.getsize(part1_ts) > 4096:
            list_txt = os.path.join(work_dir, "concat.txt")
            with open(list_txt, "w", encoding="utf-8") as lf:
                lf.write(f"file '{os.path.abspath(part1_ts)}'\n")
                lf.write(f"file '{os.path.abspath(part2_ts)}'\n")
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "warning", "-f", "concat", "-safe", "0", "-i", list_txt, "-c", "copy", combined_ts],
                check=True,
            )
            audio_source = combined_ts
        else:
            audio_source = part2_ts

        if cover_file and os.path.isfile(cover_file):
            shutil.copyfile(cover_file, cover_path)
        else:
            download_cover(cover_file, covers_base_url, cover_path)

        try:
            dur_sec = probe_duration(audio_source)
        except Exception:
            dur_sec = None

        mux_mp4(cover_path, audio_source, mp4_path, dur_sec)
        default_title, default_desc = get_default_youtube_metadata(show_name, date_label)
        yt_title = f"[CRUDO] {default_title}"

        res = subprocess.run(
            [
                sys.executable, upload_script,
                f"--file={mp4_path}",
                f"--title={yt_title}",
                f"--description={default_desc}",
                "--privacy=private",
                f"--slot-index={slot_idx}",
                f"--out-video-id={raw_id_file}",
            ],
            check=False,
        )
        if res.returncode == 0:
            with open(os.path.join(out_dir, "uploaded.ok"), "w", encoding="utf-8") as uf:
                uf.write(datetime.now(LIMA_TZ).isoformat() + "\n")
            if os.path.isfile(raw_id_file):
                with open(raw_id_file, "r", encoding="utf-8") as rf:
                    raw_vid = rf.read().strip()
                if raw_vid:
                    with open(os.path.join(out_dir, "video_id.txt"), "w", encoding="utf-8") as vf:
                        vf.write(raw_vid + "\n")
            print(f"✅ [Checkpoint Noche] '{show_name}' subido en Privado a YouTube (no se repetirá en night_finalize).")
            return True
        print(f"::warning::[Checkpoint Noche] Falló subida temprana de '{show_name}'; se reintentará en night_finalize.")
        return False
    except Exception as e:
        print(f"::warning::[Checkpoint Noche] Error en '{show_name}': {e}; se reintentará en night_finalize.")
        return False
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def checkpoint_upload_worker(
    finished_queue: list[dict],
    queue_lock,
    stop_event: threading.Event,
    covers_base_url: str,
):
    """Revisa checkpoints (+20 min: 20:20, 22:20, 00:20, 02:20, 04:20 Lima) y sube programas ya terminados."""
    uploaded_keys = set()
    slot_idx = 0
    while not stop_event.is_set():
        now_dt = datetime.now(LIMA_TZ)
        if now_dt.hour in UPLOAD_CHECKPOINT_HOURS and UPLOAD_CHECKPOINT_MINUTE <= now_dt.minute < UPLOAD_CHECKPOINT_MINUTE + 15:
            with queue_lock:
                pending = [
                    e for e in finished_queue
                    if f"{e['slug']}__{e['date']}" not in uploaded_keys
                ]
            for entry in pending:
                if stop_event.is_set():
                    break
                slot_idx += 1
                key = f"{entry['slug']}__{entry['date']}"
                if upload_finished_night_show(entry, covers_base_url, slot_idx):
                    uploaded_keys.add(key)
        stop_event.wait(20.0)


def record_single_show(
    show: dict,
    station: dict,
    start_min: int,
    end_min: int,
    part_num: int,
    logical_date_str: str,
    fixed_proxy: str,
    vpn_mgr: VpnManager | None,
    finished_queue: list[dict] | None = None,
    queue_lock=None,
):
    slug = safe_slug(show["name"])
    out_dir = os.path.join("captured", f"{slug}__{logical_date_str}__part_{part_num}")
    os.makedirs(out_dir, exist_ok=True)

    # Guardar metadata del show
    meta = {
        "name": show["name"],
        "slug": slug,
        "cover": show["cover"],
        "date": logical_date_str,
        "part": part_num,
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # Esperar hasta la hora exacta de inicio de este show
    while True:
        _, _, _, curr_min = get_logical_now()
        wait_sec = (start_min - curr_min) * 60
        if wait_sec <= 1:
            break
        sleep_step = min(30.0, wait_sec)
        time.sleep(sleep_step)

    _, _, _, curr_min = get_logical_now()
    duration_sec = int(max(0, (end_min - curr_min) * 60))
    if duration_sec < 10:
        print(f"[{show['name']}] Tiempo restante menor a 10s ({duration_sec}s), omitiendo.")
        return

    print(f"--> [{show['name']}] Iniciando captura Parte {part_num} por {duration_sec}s ({duration_sec/60:.1f} min)...")

    target_end_ts = time.time() + duration_sec
    frag_idx = 1
    frag_files = []
    fail_streak = 0
    needs_vpn = station.get("use_vpn", True)

    while time.time() < target_end_ts:
        remaining = int(target_end_ts - time.time())
        if remaining <= 2:
            break

        active_proxy = ""
        if needs_vpn:
            if fixed_proxy:
                active_proxy = fixed_proxy
            elif vpn_mgr and vpn_mgr.has_configs():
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
            "timeout", "--signal=INT", "--kill-after=10", str(remaining + 20),
            "ffmpeg", "-y", "-loglevel", "warning",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-rw_timeout", "15000000",
        ]
        if use_vpn:
            cmd += ["-http_proxy", active_proxy]

        cmd += [
            "-i", station["url"],
            "-t", str(remaining),
            "-c:a", "copy",
            "-f", "mpegts",
            frag_path,
        ]

        t0 = time.time()
        subprocess.run(cmd, env=env)
        elapsed = time.time() - t0

        got_audio = os.path.isfile(frag_path) and os.path.getsize(frag_path) > 4096
        if got_audio:
            frag_files.append(frag_path)
            fail_streak = 0
        else:
            if os.path.isfile(frag_path):
                try:
                    os.remove(frag_path)
                except OSError:
                    pass
            fail_streak += 1

        # Si el fragmento terminó antes de tiempo, verificar salud del túnel VPN y rotar si murió
        if time.time() < target_end_ts - 5:
            if needs_vpn and vpn_mgr and vpn_mgr.has_configs() and (not got_audio or elapsed < 25):
                vpn_mgr.handle_stream_failure()

        frag_idx += 1
        time.sleep(min(5, max(1, fail_streak)))

    if not frag_files:
        print(f"⚠️ [{show['name']}] No se capturaron fragmentos de audio.")
        return

    part_ts = os.path.join(out_dir, f"part_{part_num}.ts")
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
    print(f"✅ [{show['name']}] Parte {part_num} finalizada ({size_mb:.1f} MB).")

    # En night_block_2, registrar programas que terminan antes de las 3:30 AM para subida temprana en checkpoint
    if finished_queue is not None and queue_lock is not None and part_num == 2 and end_min < (27 * 60 + 30):
        if os.path.isfile(part_ts) and os.path.getsize(part_ts) > 4096:
            with queue_lock:
                finished_queue.append({
                    "name": show["name"],
                    "slug": slug,
                    "date": logical_date_str,
                    "cover": show["cover"],
                    "part_ts": part_ts,
                    "out_dir": out_dir,
                })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--window",
        required=True,
        choices=["daytime_12", "daytime_15", "viva_night", "night_early_20", "night_mid_24", "night_block_1", "night_block_2"],
    )
    parser.add_argument("--override-day", type=int, default=-1, help="Opcional: forzar día (0=Dom..6=Sáb)")
    parser.add_argument("--proxy", default=os.environ.get("STREAM_HTTP_PROXY", ""))
    args = parser.parse_args()

    with open("config/schedule.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)

    now, logical_date, js_day, curr_min = get_logical_now()
    if args.override_day >= 0:
        js_day = args.override_day

    logical_date_str = logical_date.strftime("%Y-%m-%d")
    early_buf = cfg.get("early_buffer_minutes", 10)
    end_buf = cfg.get("end_buffer_minutes", 2)

    print(f"=================================================================")
    print(f" Ventana: {args.window} | Hora Lima: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f" Día lógico: {logical_date_str} (js_day={js_day})")
    print(f"=================================================================")

    # Punto de corte entre Bloque 1 y Bloque 2 de la noche: 22:50 (1370 min)
    # Permite que Sáb/Dom (5:50 PM - 10:50 PM = 5h) y Bloque 2 (10:50 PM - 4:02 AM = 5h 12m) no superen las 6h de GitHub
    SPLIT_MIN = 22 * 60 + 50

    tasks = []
    for show in cfg["shows"]:
        if not show.get("enabled", True):
            continue
        if js_day not in show["days"]:
            continue

        s_min = parse_hhmm(show["start"]) - early_buf
        e_min = parse_hhmm(show["end"]) + end_buf

        if args.window in ("daytime_12", "daytime_15", "viva_night", "night_early_20", "night_mid_24"):
            if show["window"] == args.window:
                tasks.append((show, s_min, e_min, 1))
        elif args.window == "night_block_1":
            if show["window"] == "night" and s_min < SPLIT_MIN:
                tasks.append((show, s_min, min(e_min, SPLIT_MIN), 1))
        elif args.window == "night_block_2":
            if show["window"] == "night" and e_min > SPLIT_MIN:
                tasks.append((show, max(s_min, SPLIT_MIN), e_min, 2))

    if not tasks:
        print(f"ℹ️ No hay programas activos para la ventana '{args.window}' en día {js_day}. Saliendo.")
        return

    earliest_start = min(s_m for _, s_m, _, _ in tasks)
    lead_minutes = earliest_start - curr_min
    if args.override_day < 0 and lead_minutes > 65:
        print(
            f"⏭️ Runner disparado demasiado temprano ({lead_minutes:.1f} min antes del inicio; máx. permitido 65 min). "
            "Saliendo de inmediato para no consumir timeout ni bloquear el cron puntual de Cloudflare."
        )
        return

    print(f"Programas programados en esta ventana ({len(tasks)}):")
    for show, s_m, e_m, p in tasks:
        print(f"  - {show['name']} (Parte {p}): min {s_m} -> min {e_m} ({(e_m - s_m)} min)")

    vpn_tasks = [s_m for show, s_m, _, _ in tasks if cfg["stations"][show["station"]].get("use_vpn", True)]
    fixed_proxy = args.proxy.strip()
    vpn_mgr = None if fixed_proxy else VpnManager()

    if vpn_tasks and vpn_mgr and vpn_mgr.has_configs():
        earliest_vpn_start = min(vpn_tasks)
        print(f"⏳ VPN con failover activo ({len(vpn_mgr.configs)} servidor(es) configurado(s)).")
        while True:
            _, _, _, c_min = get_logical_now()
            wait_sec = (earliest_vpn_start - 0.75 - c_min) * 60
            if wait_sec <= 1:
                break
            time.sleep(min(30.0, wait_sec))
        vpn_mgr.ensure_healthy()

    finished_queue: list[dict] | None = [] if args.window == "night_block_2" else None
    queue_lock = threading.Lock() if args.window == "night_block_2" else None
    stop_uploader = threading.Event()
    uploader_thread = None
    if args.window == "night_block_2":
        uploader_thread = threading.Thread(
            target=checkpoint_upload_worker,
            args=(finished_queue, queue_lock, stop_uploader, cfg.get("covers_base_url", "")),
            daemon=True,
        )
        uploader_thread.start()

    threads = []
    try:
        for show, s_m, e_m, p in tasks:
            station = cfg["stations"][show["station"]]
            t = threading.Thread(
                target=record_single_show,
                args=(show, station, s_m, e_m, p, logical_date_str, fixed_proxy, vpn_mgr, finished_queue, queue_lock),
            )
            t.start()
            threads.append(t)

        for t in threads:
            t.join()
    finally:
        stop_uploader.set()
        if uploader_thread:
            uploader_thread.join(timeout=180)
        if vpn_mgr:
            vpn_mgr.stop()

    print("=================================================================")
    print(f" VENTANA {args.window} FINALIZADA.")
    print("=================================================================")


if __name__ == "__main__":
    main()
