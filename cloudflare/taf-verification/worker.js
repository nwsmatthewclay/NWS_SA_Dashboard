const STATIONS = [
  "KBTV", "KPBG", "KEFK", "KMSS", "KRUT", "KMPV", "KSLK"
];

const IEM_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py";
const SOURCE = "IEM_HFMETAR_5MIN";
const LOOKBACK_HOURS = 3;

function corsHeaders() {
  return {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Content-Type": "application/json; charset=utf-8"
  };
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: corsHeaders()
  });
}

function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = "";
  let quoted = false;

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') {
        field += '"';
        i++;
      } else if (ch === '"') {
        quoted = false;
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      quoted = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\n") {
      row.push(field.replace(/\r$/, ""));
      if (row.some(value => value !== "")) rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }

  if (field.length || row.length) {
    row.push(field.replace(/\r$/, ""));
    if (row.some(value => value !== "")) rows.push(row);
  }

  if (!rows.length) return [];
  const headers = rows.shift().map(value => value.trim());
  return rows.map(values => {
    const record = {};
    headers.forEach((header, index) => {
      record[header] = values[index] === undefined ? "" : values[index].trim();
    });
    return record;
  });
}

function numberOrNull(value) {
  if (value === undefined || value === null || value === "" || value === "M") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function parseValidTime(value) {
  if (!value) return null;
  const normalized = value.includes("T") ? value : value.replace(" ", "T");
  const withZone = /Z$|[+-]\d{2}:?\d{2}$/.test(normalized) ? normalized : normalized + "Z";
  const milliseconds = Date.parse(withZone);
  return Number.isFinite(milliseconds) ? Math.floor(milliseconds / 1000) : null;
}

function getCeiling(record) {
  let skyConditionReported = false;
  for (let layer = 1; layer <= 6; layer++) {
    const cover = String(record["skyc" + layer] || "").trim().toUpperCase();
    const height = numberOrNull(record["skyl" + layer]);
    if (cover && cover !== "M") skyConditionReported = true;
    if (["BKN", "OVC", "VV"].includes(cover) && height !== null) return height;
  }
  // A reported clear, few, or scattered sky has no ceiling. Use a high
  // sentinel value so visibility alone can determine the flight category.
  return skyConditionReported ? 99999 : null;
}

function flightCategory(visibility, ceiling) {
  if (visibility === null || ceiling === null) return null;
  if (visibility < 1 || ceiling < 500) return "LIFR";
  if (visibility < 3 || ceiling < 1000) return "IFR";
  if (visibility <= 5 || ceiling <= 3000) return "MVFR";
  return "VFR";
}

async function sha256(value) {
  const bytes = new TextEncoder().encode(value);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest))
    .map(byte => byte.toString(16).padStart(2, "0"))
    .join("");
}

async function ensureStations(db) {
  const names = {
    KBTV: "Burlington International Airport",
    KPBG: "Plattsburgh International Airport",
    KEFK: "Newport State Airport",
    KMSS: "Massena International Airport",
    KRUT: "Rutland Southern Vermont Regional Airport",
    KMPV: "Edward F. Knapp State Airport",
    KSLK: "Adirondack Regional Airport"
  };
  const statements = STATIONS.map(station =>
    db.prepare("INSERT OR IGNORE INTO stations (station, name) VALUES (?, ?)")
      .bind(station, names[station])
  );
  await db.batch(statements);
}

async function archivePendingRows(env, runId) {
  const pendingResult = await env.DB.prepare(
    "SELECT id, station, valid_time, report_type, source, visibility_sm, ceiling_ft, observed_flight_category, raw_json, record_hash " +
    "FROM observations WHERE archived_at IS NULL ORDER BY valid_time LIMIT 10000"
  ).all();
  const pending = pendingResult.results || [];
  if (!pending.length) return 0;

  const groups = new Map();
  for (const row of pending) {
    const date = new Date(row.valid_time * 1000);
    const day = date.toISOString().slice(0, 10);
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(row);
  }

  let archivedCount = 0;
  for (const [day, rows] of groups.entries()) {
    const lines = rows.map(row => JSON.stringify(row)).join("\n") + "\n";
    const stream = new CompressionStream("gzip");
    const writer = stream.writable.getWriter();
    await writer.write(new TextEncoder().encode(lines));
    await writer.close();
    const compressed = await new Response(stream.readable).arrayBuffer();
    const key = "taf-verification/observations/" + day.slice(0, 4) + "/" +
      day.slice(5, 7) + "/" + day.slice(8, 10) + "/run-" + runId + ".ndjson.gz";
    await env.ARCHIVE.put(key, compressed, {
      httpMetadata: {
        contentType: "application/x-ndjson",
        contentEncoding: "gzip"
      },
      customMetadata: {
        source: SOURCE,
        observation_date: day,
        run_id: String(runId),
        row_count: String(rows.length)
      }
    });

    // Mark each date archived only after its R2 object has been written.
    const archivedAt = Math.floor(Date.now() / 1000);
    const updates = rows.map(row =>
      env.DB.prepare("UPDATE observations SET archived_at = ? WHERE id = ?")
        .bind(archivedAt, row.id)
    );
    for (let offset = 0; offset < updates.length; offset += 50) {
      await env.DB.batch(updates.slice(offset, offset + 50));
    }
    archivedCount += rows.length;
  }
  return archivedCount;
}

async function runIngestion(env) {
  const startedAt = Math.floor(Date.now() / 1000);
  const runInsert = await env.DB.prepare(
    "INSERT INTO ingest_runs (source, started_at, status, stations_queried) VALUES (?, ?, 'running', ?)"
  ).bind(SOURCE, startedAt, STATIONS.length).run();
  const runId = runInsert.meta.last_row_id;

  try {
    await ensureStations(env.DB);

    const params = new URLSearchParams();
    STATIONS.forEach(station => params.append("station", station));
    params.set("data", "all");
    params.set("hours", String(LOOKBACK_HOURS));
    params.set("tz", "UTC");
    params.set("format", "onlycomma");
    params.set("missing", "M");
    params.set("trace", "T");
    params.set("direct", "no");
    params.set("report_type", "1");

    const response = await fetch(IEM_URL + "?" + params.toString(), {
      headers: {
        "User-Agent": "BTV-TAF-Verification/1.0 (NWS Burlington forecast verification)",
        "Accept": "text/csv,text/plain"
      }
    });

    if (!response.ok) {
      const detail = (await response.text()).slice(0, 1000);
      throw new Error("IEM returned HTTP " + response.status + ": " + detail);
    }

    const csv = await response.text();
    if (csv.startsWith("<") || csv.toLowerCase().includes("error")) {
      throw new Error("IEM response did not look like CSV: " + csv.slice(0, 500));
    }

    const records = parseCsv(csv);
    const now = Math.floor(Date.now() / 1000);
    let inserted = 0;
    const statements = [];

    for (const record of records) {
      const station = String(record.station || "").toUpperCase();
      const validTime = parseValidTime(record.valid);
      if (!STATIONS.includes(station) || validTime === null) continue;

      const visibility = numberOrNull(record.vsby);
      const ceiling = getCeiling(record);
      const category = flightCategory(visibility, ceiling);
      const rawJson = JSON.stringify(record);
      const hash = await sha256(rawJson);

      statements.push(
        env.DB.prepare(
          "INSERT OR IGNORE INTO observations " +
          "(station, valid_time, report_type, source, visibility_sm, ceiling_ft, observed_flight_category, raw_json, record_hash, first_seen_at, last_seen_at) " +
          "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)"
        ).bind(
          station, validTime, SOURCE, visibility, ceiling, category,
          rawJson, hash, now, now
        )
      );
    }

    for (let offset = 0; offset < statements.length; offset += 50) {
      const batch = statements.slice(offset, offset + 50);
      const results = await env.DB.batch(batch);
      inserted += results.reduce((total, result) => total + (result.meta.changes || 0), 0);
    }

    const archived = await archivePendingRows(env, runId);

    // Keep D1 as the fast 90-day working set. R2 is the durable archive.
    const retentionCutoff = Math.floor(Date.now() / 1000) - (90 * 24 * 60 * 60);
    await env.DB.prepare(
      "DELETE FROM observations WHERE valid_time < ? AND archived_at IS NOT NULL"
    ).bind(retentionCutoff).run();

    await env.DB.prepare(
      "UPDATE ingest_runs SET completed_at = ?, status = 'success', rows_received = ?, rows_inserted = ?, rows_archived = ? WHERE id = ?"
    ).bind(Math.floor(Date.now() / 1000), records.length, inserted, archived, runId).run();

    return {
      success: true,
      run_id: runId,
      rows_received: records.length,
      rows_inserted: inserted,
      rows_archived: archived,
      stations: STATIONS,
      source: SOURCE
    };
  } catch (error) {
    await env.DB.prepare(
      "UPDATE ingest_runs SET completed_at = ?, status = 'error', error_message = ? WHERE id = ?"
    ).bind(
      Math.floor(Date.now() / 1000),
      String(error && error.message ? error.message : error).slice(0, 2000),
      runId
    ).run();
    throw error;
  }
}

function parseTimeParam(value) {
  if (!value) return null;
  if (/^\d+$/.test(value)) return Number(value);
  const milliseconds = Date.parse(value);
  return Number.isFinite(milliseconds) ? Math.floor(milliseconds / 1000) : null;
}

async function handleRequest(request, env) {
  const url = new URL(request.url);
  const path = url.pathname;

  if (request.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: corsHeaders() });
  }

  if (path === "/health" && request.method === "GET") {
    const count = await env.DB.prepare("SELECT COUNT(*) AS count FROM observations").first();
    const latest = await env.DB.prepare(
      "SELECT MAX(valid_time) AS latest_observation FROM observations"
    ).first();
    const lastRun = await env.DB.prepare(
      "SELECT started_at, completed_at, status, rows_received, rows_inserted, error_message FROM ingest_runs ORDER BY id DESC LIMIT 1"
    ).first();
    return json({
      status: "ok",
      service: "BTV TAF Verification",
      observation_count: count ? count.count : 0,
      latest_observation: latest ? latest.latest_observation : null,
      last_ingest: lastRun || null
    });
  }

  if (path === "/stations" && request.method === "GET") {
    const result = await env.DB.prepare(
      "SELECT s.station, s.name, s.enabled, MAX(o.valid_time) AS latest_observation " +
      "FROM stations s LEFT JOIN observations o ON o.station = s.station " +
      "GROUP BY s.station ORDER BY s.station"
    ).all();
    return json({ stations: result.results || [] });
  }

  if (path === "/observations" && request.method === "GET") {
    const station = (url.searchParams.get("station") || "").toUpperCase();
    const start = parseTimeParam(url.searchParams.get("start"));
    const end = parseTimeParam(url.searchParams.get("end"));
    const limit = Math.min(Math.max(Number(url.searchParams.get("limit") || 500), 1), 2000);

    let sql = "SELECT station, valid_time, report_type, source, visibility_sm, ceiling_ft, observed_flight_category, raw_json " +
      "FROM observations WHERE 1=1";
    const bindings = [];

    if (station) {
      sql += " AND station = ?";
      bindings.push(station);
    }
    if (start !== null) {
      sql += " AND valid_time >= ?";
      bindings.push(start);
    }
    if (end !== null) {
      sql += " AND valid_time < ?";
      bindings.push(end);
    }
    sql += " ORDER BY valid_time DESC LIMIT ?";
    bindings.push(limit);

    const result = await env.DB.prepare(sql).bind(...bindings).all();
    return json({
      count: (result.results || []).length,
      observations: result.results || []
    });
  }

  if (path === "/admin/ingest" && request.method === "POST") {
    if (!env.INGEST_SECRET) return json({ error: "Manual ingestion is not configured." }, 503);
    const auth = request.headers.get("Authorization") || "";
    if (auth !== "Bearer " + env.INGEST_SECRET) return json({ error: "Unauthorized" }, 401);
    try {
      return json(await runIngestion(env));
    } catch (error) {
      return json({ success: false, error: String(error.message || error) }, 502);
    }
  }

  return json({ error: "Not found" }, 404);
}

export default {
  async fetch(request, env) {
    try {
      return await handleRequest(request, env);
    } catch (error) {
      return json({ error: String(error.message || error) }, 500);
    }
  },

  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runIngestion(env));
  }
};
