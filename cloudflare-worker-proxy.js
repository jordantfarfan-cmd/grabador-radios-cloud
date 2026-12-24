/**
 * Puente CORS + Disparador Cron Puntual (Cloudflare Workers gratis) para b3TNvjWd®
 *
 * 1) fetch(): Puente CORS seguro para escuchar Audio Guías (Previews_*) directo en https://b3tnvjwd.web.app/
 * 2) scheduled(): Disparador automático puntual hacia GitHub Actions (workflow_dispatch)
 *    sin las demoras/saltos de cola del cron nativo de GitHub.
 *
 * Configuración en Cloudflare Dashboard (Workers & Pages -> b3tnvjwd-bridge -> Settings):
 * - Variables and Secrets -> Add -> Secret: Name = GITHUB_PAT, Value = tu GitHub PAT (permiso workflow/actions)
 * - Trigger Events -> Cron Triggers -> Add 1 solo horario (plan gratis permite hasta 5):
 *     1) * /5 * * * * (sin espacio entre * y / -> corre cada 5 min y despacha tanto las
 *        ventanas fijas exactas en :20/:25 UTC como las grabaciones Ad-Hoc cada 10 min)
 */

const ALLOWED_REPO = 'jordantfarfan-cmd/grabador-radios-cloud';
const WORKFLOW_FILE = 'record_scheduled.yml';
const ADHOC_WORKFLOW_FILE = 'record_adhoc.yml';
const ADHOC_SCHEDULE_PATH = 'config/adhoc_schedule.json';
const ALLOWED_ORIGINS = new Set([
  'https://b3tnvjwd.web.app',
  'https://b3tnvjwd.firebaseapp.com',
  'http://localhost:8008',
  'http://127.0.0.1:8008',
]);

function corsHeaders(origin) {
  const allowOrigin = ALLOWED_ORIGINS.has(origin) ? origin : 'https://b3tnvjwd.web.app';
  return {
    'Access-Control-Allow-Origin': allowOrigin,
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Authorization, Content-Type',
    'Access-Control-Expose-Headers': 'Content-Length, Content-Type',
    'Vary': 'Origin',
  };
}

function ghHeaders(pat) {
  return {
    Authorization: `Bearer ${pat}`,
    Accept: 'application/vnd.github+json',
    'User-Agent': 'b3tnvjwd-cf-bridge',
    'X-GitHub-Api-Version': '2022-11-28',
  };
}

const WINDOW_JOB_NAMES = {
  daytime_12: ['daytime_12'],
  daytime_15: ['daytime_15'],
  viva_night: ['viva_night'],
  night_early_20: ['night_early_20'],
  night_mid_24: ['night_mid_24'],
  night: ['night_block_1', 'night_block_2'],
};

async function isWindowAlreadyActive(pat, windowName) {
  const expectedJobs = WINDOW_JOB_NAMES[windowName] || [windowName];
  const runsRes = await fetch(
    `https://api.github.com/repos/${ALLOWED_REPO}/actions/workflows/${WORKFLOW_FILE}/runs?per_page=8`,
    { headers: ghHeaders(pat) }
  );
  if (!runsRes.ok) return false;
  const runsData = await runsRes.json();
  const activeRuns = (runsData.workflow_runs || []).filter(
    r => r.status === 'in_progress' || r.status === 'queued' || r.status === 'waiting'
  );
  for (const r of activeRuns) {
    const jRes = await fetch(
      `https://api.github.com/repos/${ALLOWED_REPO}/actions/runs/${r.id}/jobs`,
      { headers: ghHeaders(pat) }
    );
    if (!jRes.ok) continue;
    const jData = await jRes.json();
    if ((jData.jobs || []).some(j => expectedJobs.includes(j.name) && (j.status === 'in_progress' || j.status === 'queued'))) {
      return true;
    }
  }
  return false;
}

async function dispatchWindow(pat, windowName) {
  if (await isWindowAlreadyActive(pat, windowName)) {
    console.log(`[SKIP] Ventana '${windowName}' ya activa en GitHub Actions.`);
    return;
  }
  const res = await fetch(
    `https://api.github.com/repos/${ALLOWED_REPO}/actions/workflows/${WORKFLOW_FILE}/dispatches`,
    {
      method: 'POST',
      headers: { ...ghHeaders(pat), 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ref: 'main',
        inputs: { window: windowName, override_day: '-1' },
      }),
    }
  );
  if (!res.ok) {
    const txt = await res.text().catch(() => '');
    throw new Error(`Dispatch '${windowName}' falló: HTTP ${res.status} ${txt}`);
  }
  console.log(`[OK] Ventana '${windowName}' lanzada puntualmente vía Cloudflare Cron.`);
}

function getWindowsForSchedule(scheduledTimeMs) {
  const dt = new Date(scheduledTimeMs || Date.now());
  const utcDay = dt.getUTCDay();   // JS getUTCDay(): 0=Dom, 1=Lun .. 5=Vie, 6=Sáb
  const utcHour = dt.getUTCHours();
  const utcMin = dt.getUTCMinutes();

  if (utcMin === 25) {
    if (utcHour === 16 && utcDay >= 1 && utcDay <= 5) return ['daytime_12'];
    if (utcHour === 19 && utcDay === 5) return ['daytime_15'];
    if (utcHour === 23 && (utcDay === 5 || utcDay === 6)) {
      return utcDay === 6 ? ['viva_night', 'night_early_20'] : ['viva_night'];
    }
    if (utcHour === 0 && utcDay === 6) return ['night', 'night_mid_24']; // Vie 7:25 PM Lima
    if (utcHour === 2 && utcDay === 0) return ['night_mid_24'];          // Sáb 9:25 PM Lima
  }
  if (utcMin === 20 && utcHour === 22 && (utcDay === 6 || utcDay === 0)) {
    return ['night'];
  }
  return [];
}

async function isAdhocAlreadyActive(pat) {
  const runsRes = await fetch(
    `https://api.github.com/repos/${ALLOWED_REPO}/actions/workflows/${ADHOC_WORKFLOW_FILE}/runs?per_page=5`,
    { headers: ghHeaders(pat) }
  );
  if (!runsRes.ok) return false;
  const runsData = await runsRes.json();
  return (runsData.workflow_runs || []).some(
    r => r.status === 'in_progress' || r.status === 'queued' || r.status === 'waiting'
  );
}

async function checkAndDispatchAdhoc(pat, scheduledTimeMs) {
  const nowMs = scheduledTimeMs || Date.now();
  const fileUrl = `https://api.github.com/repos/${ALLOWED_REPO}/contents/${ADHOC_SCHEDULE_PATH}`;
  const res = await fetch(fileUrl, { headers: ghHeaders(pat) });
  if (!res.ok) return;

  const fileData = await res.json();
  if (!fileData.content) return;

  const decoded = atob(fileData.content.replace(/\n/g, ''));
  const bytes = Uint8Array.from(decoded, c => c.charCodeAt(0));
  const jsonText = new TextDecoder().decode(bytes);
  const parsed = JSON.parse(jsonText);
  const jobs = Array.isArray(parsed.jobs) ? parsed.jobs : [];
  if (!jobs.length) return;

  let changed = false;
  let runnerAlreadyActive = null;
  for (const job of jobs) {
    if (job.status === 'dispatched' || job.status === 'done') continue;
    if (!job.date || !job.start || !job.end || !job.id) continue;

    const startMs = new Date(`${job.date}T${job.start}:00-05:00`).getTime();
    let endMs = new Date(`${job.date}T${job.end}:00-05:00`).getTime();
    if (endMs <= startMs) endMs += 24 * 60 * 60 * 1000;

    // Disparar si faltan <= 15 minutos para el inicio y aún no terminó
    if (nowMs >= startMs - 15 * 60 * 1000 && nowMs < endMs - 60 * 1000) {
      if (runnerAlreadyActive === null) {
        runnerAlreadyActive = await isAdhocAlreadyActive(pat);
      }
      if (runnerAlreadyActive) {
        // El runner multihilo ya está activo y cubre los Ad-Hoc solapados: evitar encolar runs duplicados
        job.status = 'dispatched';
        job.dispatched_at = new Date(nowMs).toISOString();
        changed = true;
        console.log(`[SKIP-DUP] Runner Ad-Hoc multihilo ya activo; '${job.name}' (${job.id}) marcado como cubierto.`);
        continue;
      }

      const dispRes = await fetch(
        `https://api.github.com/repos/${ALLOWED_REPO}/actions/workflows/${ADHOC_WORKFLOW_FILE}/dispatches`,
        {
          method: 'POST',
          headers: { ...ghHeaders(pat), 'Content-Type': 'application/json' },
          body: JSON.stringify({
            ref: 'main',
            inputs: { job_id: String(job.id) },
          }),
        }
      );
      if (dispRes.ok) {
        job.status = 'dispatched';
        job.dispatched_at = new Date(nowMs).toISOString();
        changed = true;
        runnerAlreadyActive = true;
        console.log(`[OK] Ad-Hoc '${job.name}' (${job.id}) disparado.`);
      } else {
        const txt = await dispRes.text().catch(() => '');
        console.error(`[ERR] Ad-Hoc '${job.id}' falló: HTTP ${dispRes.status} ${txt}`);
      }
    }
  }

  if (changed) {
    const updatedStr = JSON.stringify({ jobs }, null, 2) + '\n';
    const encBytes = new TextEncoder().encode(updatedStr);
    let bin = '';
    for (const b of encBytes) bin += String.fromCharCode(b);
    const b64 = btoa(bin);

    await fetch(fileUrl, {
      method: 'PUT',
      headers: { ...ghHeaders(pat), 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: 'chore: marcar grabación ad-hoc como disparada',
        content: b64,
        sha: fileData.sha,
      }),
    });
  }
}

export default {
  async fetch(request, env) {
    const origin = request.headers.get('Origin') || '';
    const cors = corsHeaders(origin);

    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: cors });
    }

    const url = new URL(request.url);

    // Endpoint seguro para refrescar access_token temporal (1h) de YouTube usando YT_TOKEN_2
    if (url.pathname === '/yt-token') {
      if (request.method !== 'POST') {
        return new Response('Method not allowed', { status: 405, headers: cors });
      }

      const auth = (request.headers.get('Authorization') || '').trim();
      const expectedPat = (env?.GITHUB_PAT || '').trim();
      if (!auth || !auth.toLowerCase().startsWith('bearer ')) {
        return new Response(JSON.stringify({ error: 'No autorizado (falta PAT en la llavecita)' }), {
          status: 401,
          headers: { ...cors, 'Content-Type': 'application/json' },
        });
      }

      let isAuthorized = Boolean(expectedPat && auth === `Bearer ${expectedPat}`);
      if (!isAuthorized) {
        // Permite cualquier PAT válido con permiso de escritura (push/admin) en ALLOWED_REPO
        const verifyRes = await fetch(`https://api.github.com/repos/${ALLOWED_REPO}`, {
          headers: {
            Authorization: auth,
            Accept: 'application/vnd.github+json',
            'User-Agent': 'b3tnvjwd-cf-bridge',
          },
        });
        if (verifyRes.ok) {
          const repoData = await verifyRes.json().catch(() => ({}));
          if (repoData?.permissions?.push || repoData?.permissions?.admin) {
            isAuthorized = true;
          }
        }
      }

      if (!isAuthorized) {
        return new Response(JSON.stringify({ error: 'No autorizado (PAT sin permiso de escritura en el repo)' }), {
          status: 401,
          headers: { ...cors, 'Content-Type': 'application/json' },
        });
      }

      const ytRaw = (env?.YT_TOKEN_2 || '').trim();
      if (!ytRaw) {
        return new Response(JSON.stringify({ error: 'Falta el secreto YT_TOKEN_2 en Cloudflare Worker' }), {
          status: 500,
          headers: { ...cors, 'Content-Type': 'application/json' },
        });
      }

      let ytInfo;
      try {
        ytInfo = JSON.parse(ytRaw);
      } catch {
        return new Response(JSON.stringify({ error: 'YT_TOKEN_2 no es un JSON válido' }), {
          status: 500,
          headers: { ...cors, 'Content-Type': 'application/json' },
        });
      }

      const tokenUri = ytInfo.token_uri || 'https://oauth2.googleapis.com/token';
      const form = new URLSearchParams({
        client_id: ytInfo.client_id || '',
        client_secret: ytInfo.client_secret || '',
        refresh_token: ytInfo.refresh_token || '',
        grant_type: 'refresh_token',
      });

      const googleRes = await fetch(tokenUri, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: form.toString(),
      });
      const googleData = await googleRes.json().catch(() => ({}));

      if (!googleRes.ok || !googleData.access_token) {
        return new Response(JSON.stringify({
          error: googleData.error_description || googleData.error || 'Error al refrescar token de YouTube',
        }), {
          status: 502,
          headers: { ...cors, 'Content-Type': 'application/json' },
        });
      }

      return new Response(JSON.stringify({
        access_token: googleData.access_token,
        expires_in: googleData.expires_in || 3599,
        token_type: googleData.token_type || 'Bearer',
      }), {
        status: 200,
        headers: { ...cors, 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
      });
    }

    if (request.method !== 'GET') {
      return new Response('Method not allowed', { status: 405, headers: cors });
    }

    const id = (url.searchParams.get('id') || '').trim();
    if (!/^\d+$/.test(id)) {
      return new Response('Missing or invalid artifact id', { status: 400, headers: cors });
    }

    const auth = request.headers.get('Authorization') || '';
    if (!auth) {
      return new Response('Missing Authorization header', { status: 401, headers: cors });
    }

    const ghRes = await fetch(
      `https://api.github.com/repos/${ALLOWED_REPO}/actions/artifacts/${id}/zip`,
      {
        headers: {
          Authorization: auth,
          Accept: 'application/vnd.github+json',
          'User-Agent': 'b3tnvjwd-cf-bridge',
        },
        redirect: 'manual',
      }
    );

    const upstream =
      ghRes.status >= 300 && ghRes.status < 400 && ghRes.headers.get('location')
        ? await fetch(ghRes.headers.get('location'))
        : ghRes;

    const headers = new Headers(cors);
    const ct = upstream.headers.get('content-type');
    const cl = upstream.headers.get('content-length');
    if (ct) headers.set('Content-Type', ct);
    if (cl) headers.set('Content-Length', cl);

    return new Response(upstream.body, {
      status: upstream.status,
      headers,
    });
  },

  async scheduled(event, env, ctx) {
    const pat = (env.GITHUB_PAT || '').trim();
    if (!pat) {
      console.error('Falta el secreto GITHUB_PAT en el Worker de Cloudflare.');
      return;
    }

    const tasks = [];
    const windows = getWindowsForSchedule(event.scheduledTime);
    for (const w of windows) {
      tasks.push(dispatchWindow(pat, w));
    }

    // Revisar grabaciones Ad-Hoc cada 10 minutos (minutos 00, 10, 20, 30, 40, 50)
    const utcMin = new Date(event.scheduledTime || Date.now()).getUTCMinutes();
    if (utcMin % 10 === 0) {
      tasks.push(checkAndDispatchAdhoc(pat, event.scheduledTime));
    }

    if (tasks.length) {
      ctx.waitUntil(Promise.all(tasks));
    }
  },
};
