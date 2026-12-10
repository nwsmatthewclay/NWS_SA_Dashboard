PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS stations (
  station TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  added_at INTEGER NOT NULL DEFAULT (unixepoch())
);

INSERT OR IGNORE INTO stations (station, name) VALUES
  ('KBTV', 'Burlington International Airport'),
  ('KPBG', 'Plattsburgh International Airport'),
  ('KEFK', 'Newport State Airport'),
  ('KMSS', 'Massena International Airport'),
  ('KRUT', 'Rutland Southern Vermont Regional Airport'),
  ('KMPV', 'Edward F. Knapp State Airport'),
  ('KSLK', 'Adirondack Regional Airport');

CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  station TEXT NOT NULL,
  valid_time INTEGER NOT NULL,
  report_type INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'IEM_HFMETAR_5MIN',
  visibility_sm REAL,
  ceiling_ft REAL,
  observed_flight_category TEXT,
  raw_json TEXT NOT NULL,
  record_hash TEXT NOT NULL,
  archived_at INTEGER,
  first_seen_at INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL,
  FOREIGN KEY (station) REFERENCES stations(station),
  UNIQUE (station, valid_time, report_type, record_hash)
);

CREATE INDEX IF NOT EXISTS idx_obs_station_valid
  ON observations (station, valid_time DESC);
CREATE INDEX IF NOT EXISTS idx_obs_valid
  ON observations (valid_time DESC);
CREATE INDEX IF NOT EXISTS idx_obs_category_valid
  ON observations (observed_flight_category, valid_time DESC);

CREATE TABLE IF NOT EXISTS taf_products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id TEXT,
  station TEXT NOT NULL,
  issued_at INTEGER NOT NULL,
  valid_start INTEGER,
  valid_end INTEGER,
  product_type TEXT,
  is_amendment INTEGER NOT NULL DEFAULT 0,
  raw_taf TEXT NOT NULL,
  source_json TEXT,
  record_hash TEXT NOT NULL,
  ingested_at INTEGER NOT NULL,
  FOREIGN KEY (station) REFERENCES stations(station),
  UNIQUE (station, issued_at, record_hash)
);

CREATE INDEX IF NOT EXISTS idx_taf_station_issued
  ON taf_products (station, issued_at DESC);
CREATE INDEX IF NOT EXISTS idx_taf_validity
  ON taf_products (valid_start, valid_end);

CREATE TABLE IF NOT EXISTS ingest_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  started_at INTEGER NOT NULL,
  completed_at INTEGER,
  status TEXT NOT NULL,
  rows_received INTEGER NOT NULL DEFAULT 0,
  rows_inserted INTEGER NOT NULL DEFAULT 0,
  rows_archived INTEGER NOT NULL DEFAULT 0,
  stations_queried INTEGER NOT NULL DEFAULT 0,
  error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_ingest_started
  ON ingest_runs (started_at DESC);
