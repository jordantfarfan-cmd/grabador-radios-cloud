#!/usr/bin/env python3
"""
Orquestador Multihilo de Capturas Ad-Hoc (Fecha y Horario Perú)
- Graba TODAS las grabaciones Ad-Hoc activas/solapadas en 1 SOLO runner de GitHub,
  compartiendo 1 único túnel ProtonVPN (Cuenta C dedicada por defecto, con fallback B -> A).
- Cada programa respeta su propia hora exacta de inicio y fin en America/Lima.
- Si alguna grabación supera --max-minutes (default 315 min = 5h 15m), emite needs_next=true
  para que el siguiente job (part_2 .. part_5) continúe grabando sin cortes.
- Guarda cada programa en captured/<SLUG>__<FECHA>__part_<N>/ para que finalize_audio.py
  y auto_upload.py unan, generen previews y suban cada uno de forma 100% independiente.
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
UPLOAD_CHECKPOINT_MINUTE = 20  # +20 min de colchón tras la hora en punto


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


def resolve_job_window(job: dict, early_buf_min: int = 10, end_buf_min: int = 2) -> tuple[datetime, datetime]:
    raw_start = parse_lima_dt(job["date"], job["start"])
    raw_end = parse_lima_dt(job["date"], job["end"])
    if raw_end <= raw_start:
        raw_end += timedelta(days=1)
    return raw_start - timedelta(minutes=early_buf_min), raw_end + timedelta(minutes=end_buf_min)


def upload_finished_job(entry: dict, covers_base_url: str) -> bool:
    """Empaqueta y sube 1 programa ya finalizado en un checkpoint intermedio."""
    has_token = any(os.environ.get(f"YT_TOKEN_{i}", "").strip() for i in range(1, 11))
    if not has_token:
        return False

    from media_utils import download_cover, format_date_es, get_default_youtube_metadata, mux_mp4, probe_duration

    show_name = entry["name"]
    slug = entry["slug"]
    date_str = entry["date"]
    cover_file = entry["cover"]
    audio_ts = entry["part_ts"]
    out_dir = entry["out_dir"]
    part_num = int(entry.get("part_num", 1))

    if not os.path.isfile(audio_ts) or os.path.getsize(audio_ts) < 10_000:
        return False

    work_dir = os.path.join("work_checkpoint", slug)
    os.makedirs(work_dir, exist_ok=True)
    combined_ts = os.path.join(work_dir, "combined.ts")
    cover_path = os.path.join(work_dir, "cover.png")
    mp4_path = os.path.join(work_dir, "raw_upload.mp4")
    raw_id_dir = os.path.join("raw_videos", slug)
    raw_id_file = os.path.join(raw_id_dir, "video_id.txt")
    upload_script = os.path.join(SCRIPT_DIR, "upload_youtube.py")

    try:
        date_label = format_date_es(date_str)
        print(f"\n⏰ [Checkpoint Subida] Empaquetando '{show_name}' ({date_label})...")

        # Unir partes previas (de prev_parts_cache/) + parte actual si es Parte 2..5
        ts_chain = []
        for prev_p in range(1, part_num):
            prev_ts = os.path.join("prev_parts_cache", f"{slug}__{date_str}__part_{prev_p}", f"part_{prev_p}.ts")
            if os.path.isfile(prev_ts) and os.path.getsize(prev_ts) > 4096:
                ts_chain.append(prev_ts)
        ts_chain.append(audio_ts)

        if len(ts_chain) > 1:
            list_txt = os.path.join(work_dir, "concat.txt")
            with open(list_txt, "w", encoding="utf-8") as lf:
                for tp in ts_chain:
                    lf.write(f"file '{os.path.abspath(tp)}'\n")
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "warning", "-f", "concat", "-safe", "0", "-i", list_txt, "-c", "copy", combined_ts],
                check=True,
            )
            audio_source = combined_ts
        else:
            audio_source = audio_ts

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
                "--slot-index=1",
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
            print(f"✅ [Checkpoint Subida] '{show_name}' subido en Privado a YouTube (no se repetirá en finalize).")
            return True
        print(f"::warning::[Checkpoint Subida] Falló subida de '{show_name}'; se reintentará en adhoc_finalize.")
        return False
    except Exception as e:
        print(f"::warning::[Checkpoint Subida] Error en '{show_name}': {e}; se reintentará en adhoc_finalize.")
        return False
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def checkpoint_upload_worker(
    finished_queue: list[dict],
    queue_lock: threading.Lock,
    stop_event: threading.Event,
    covers_base_url: str,
):
    """Revisa checkpoints (20:20, 22:20, 00:20, 02:20, 04:20 Lima) y sube de uno en uno los ya terminados."""
    uploaded_keys = set()
    while not stop_event.is_set():
        now_dt = datetime.now(LIMA_TZ)
        if now_dt.hour in UPLOAD_CHECKPOINT_HOURS and UPLOAD_CHECKPOINT_MINUTE <= now_dt.minute < UPLOAD_CHECKPOINT_MINUTE + 15:
            with queue_lock:
                pending = [
                    e for e in finished_queue
                    if e["upload_youtube"] and f"{e['slug']}__{e['date']}" not in uploaded_keys
                ]
            for entry in pending:
                if stop_event.is_set():
                    break
                key = f"{entry['slug']}__{entry['date']}"
                if upload_finished_job(entry, covers_base_url):
                    uploaded_keys.add(key)
        stop_event.wait(20.0)


def record_one_job(
    job: dict,
    stations_cfg: dict,
    part_num: int,
    block_end_dt: datetime,
    vpn_mgr: VpnManager | None,
    finished_queue: list[dict],
    queue_lock: threading.Lock,
    early_buf_min: int = 10,
    end_buf_min: int = 2,
):
    show_name = (job.get("name") or "GRABACION ADHOC").strip()
    slug = safe_slug(show_name)
    date_str = job["date"]
    start_dt, end_dt = resolve_job_window(job, early_buf_min, end_buf_min)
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
        print(f"::warning::[{show_name}] Sin stream_url válido, omitiendo.")
        return

    # Esperar hasta la hora exacta de inicio de este programa
    while True:
        now_dt = datetime.now(LIMA_TZ)
        if now_dt >= block_end_dt:
            print(f"[{show_name}] El bloque terminó antes de iniciar este programa; pasará al siguiente bloque.")
            return
        wait_sec = (start_dt - now_dt).total_seconds()
        if wait_sec <= 1:
            break
        time.sleep(min(20.0, wait_sec))

    now_dt = datetime.now(LIMA_TZ)
    part_end_dt = min(end_dt, block_end_dt)
    duration_sec = int(max(0, (part_end_dt - now_dt).total_seconds()))
    if duration_sec < 10:
        print(f"[{show_name}] Tiempo restante menor a 10s ({duration_sec}s), omitiendo Parte {part_num}.")
        return

    out_dir = os.path.join("captured", f"{slug}__{date_str}__part_{part_num}")
    os.makedirs(out_dir, exist_ok=True)
    meta = {
        "name": show_name,
        "slug": slug,
        "cover": cover_file,
        "date": date_str,
        "part": part_num,
        "adhoc": True,
        "job_id": job.get("id", ""),
        "upload_youtube": upload_yt,
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print(
        f"--> [{show_name}] Iniciando Parte {part_num} "
        f"({job['start']} -> {job['end']} Perú, capturando {duration_sec/60:.1f} min) "
        f"[{'VPN' if needs_vpn else 'DIRECTO'}]"
    )

    target_end_ts = time.time() + duration_sec
    frag_idx = 1
    frag_files = []
    fail_streak = 0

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

    if not frag_files:
        print(f"::warning::[{show_name}] No se capturó ningún fragmento válido en Parte {part_num}.")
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
    print(f"✅ [{show_name}] Parte {part_num} finalizada ({size_mb:.1f} MB).")

    # Si terminó completo dentro de este bloque (Parte 1..5), registrarlo para subida en el próximo checkpoint
    if end_dt <= block_end_dt and os.path.isfile(part_ts) and os.path.getsize(part_ts) > 4096:
        with queue_lock:
            finished_queue.append({
                "name": show_name,
                "slug": slug,
                "date": date_str,
                "cover": cover_file,
                "part_ts": part_ts,
                "out_dir": out_dir,
                "part_num": part_num,
                "upload_youtube": upload_yt,
            })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", default="", help="ID semilla (opcional; captura también todos los solapados)")
    parser.add_argument("--part", type=int, default=1, choices=[1, 2, 3, 4, 5], help="Número de parte (1 a 5)")
    parser.add_argument("--max-minutes", type=int, default=315, help="Duración máxima en minutos por job")
    args = parser.parse_args()

    sched_path = os.path.join("config", "adhoc_schedule.json")
    if not os.path.isfile(sched_path):
        print(f"::error::No existe {sched_path}")
        write_gh_output("needs_next", "false")
        sys.exit(1)

    with open(sched_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    with open(os.path.join("config", "stations.json"), "r", encoding="utf-8") as f:
        stations_cfg = json.load(f).get("stations", {})

    all_jobs = [j for j in data.get("jobs", []) if j.get("status") != "done" and j.get("date") and j.get("start") and j.get("end")]
    now_dt = datetime.now(LIMA_TZ)
    max_part_sec = max(60, int(args.max_minutes) * 60)
    block_end_dt = now_dt + timedelta(seconds=max_part_sec)

    early_buf_min = 10
    end_buf_min = 2
    covers_base_url = ""
    sched_main_path = os.path.join("config", "schedule.json")
    if os.path.isfile(sched_main_path):
        with open(sched_main_path, "r", encoding="utf-8") as sf:
            main_cfg = json.load(sf)
            covers_base_url = main_cfg.get("covers_base_url", "")
            early_buf_min = int(main_cfg.get("early_buffer_minutes", 10))
            end_buf_min = int(main_cfg.get("end_buffer_minutes", 2))

    # Seleccionar todos los trabajos activos o que empiecen dentro de este bloque
    active_jobs = []
    for j in all_jobs:
        start_dt, end_dt = resolve_job_window(j, early_buf_min, end_buf_min)
        if end_dt <= now_dt + timedelta(seconds=10):
            continue
        if start_dt <= block_end_dt:
            active_jobs.append(j)

    # Si no se encontró por ventana pero vino --job-id vigente, verificar
    if not active_jobs and args.job_id:
        seed = next((j for j in all_jobs if j.get("id") == args.job_id), None)
        if seed:
            start_dt, end_dt = resolve_job_window(seed, early_buf_min, end_buf_min)
            if end_dt > now_dt + timedelta(seconds=10):
                active_jobs.append(seed)

    if not active_jobs:
        print(f"ℹ️ No hay grabaciones Ad-Hoc activas para Parte {args.part}.")
        write_gh_output("needs_next", "false")
        write_gh_output("has_jobs", "false")
        return

    logical_date = sorted({j["date"] for j in active_jobs})[-1]
    write_gh_env("LOGICAL_DATE", logical_date)
    write_gh_output("logical_date", logical_date)
    write_gh_output("has_jobs", "true")

    # Usar 1 SOLO túnel VPN (Cuenta C dedicada; fallback automático a B -> A)
    any_needs_vpn = any(
        (
            stations_cfg.get((j.get("station") or "CUSTOM").strip(), {}).get("use_vpn", True)
            if (j.get("station") or "CUSTOM").strip() in stations_cfg
            else bool(j.get("use_vpn", True))
        )
        for j in active_jobs
    )

    vpn_mgr = None
    if any_needs_vpn:
        for slot in ("C", "B", "A"):
            cand = VpnManager(slot=slot)
            if cand.has_configs():
                vpn_mgr = cand
                print(f"🛡️ Túnel único Ad-Hoc multihilo: Cuenta {slot} ({len(cand.configs)} nodo(s))")
                break

    print(f"=================================================================")
    print(f" Captura Ad-Hoc Multihilo — Parte {args.part} ({len(active_jobs)} programa(s))")
    print(f" Hora actual Perú: {now_dt.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f" Cierre de bloque: {block_end_dt.strftime('%Y-%m-%d %H:%M:%S')}")
    for j in active_jobs:
        print(f"   • {j.get('name')} ({j.get('station')}) | {j.get('date')} {j.get('start')} -> {j.get('end')}")
    print(f"=================================================================")

    finished_queue: list[dict] = []
    queue_lock = threading.Lock()
    stop_uploader = threading.Event()
    uploader_thread = threading.Thread(
        target=checkpoint_upload_worker,
        args=(finished_queue, queue_lock, stop_uploader, covers_base_url),
        daemon=True,
    )
    uploader_thread.start()

    threads = []
    try:
        for j in active_jobs:
            t = threading.Thread(
                target=record_one_job,
                args=(j, stations_cfg, args.part, block_end_dt, vpn_mgr, finished_queue, queue_lock, early_buf_min, end_buf_min),
                daemon=False,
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

    after_dt = datetime.now(LIMA_TZ)
    still_pending = any(
        resolve_job_window(j, early_buf_min, end_buf_min)[1] > after_dt + timedelta(seconds=30)
        and resolve_job_window(j, early_buf_min, end_buf_min)[0] <= after_dt + timedelta(minutes=30)
        for j in active_jobs
    )
    needs_next = (args.part < 5) and still_pending
    write_gh_output("needs_next", "true" if needs_next else "false")
    if needs_next:
        print(f"--> Aún quedan grabaciones activas; encadenando automáticamente Parte {args.part + 1}.")
    else:
        print(f"✅ Todas las grabaciones Ad-Hoc del bloque finalizaron en Parte {args.part}.")


if __name__ == "__main__":
    main()
