# Lake Champlain Snow Case Review — December 29–30, 2026

Archived hourly NOAA/NCEP GLWU Lake Champlain 500-m surface-wind forecast snapshots from 18Z December 29 through 06Z December 30 (inclusive).

## Contents

- **2026-12-29 18Z** — [glwu_20261229_18Z_review.json](glwu_20261229_18Z_review.json) (source commit: `e8c4dcc6ef5439ff0c8e83899f606ca7579b1e81`)
- **2026-12-29 19Z** — [glwu_20261229_19Z_review.json](glwu_20261229_19Z_review.json) (source commit: `04f9cc7b3cf419ece87f8186426ebcc1f592a0b1`)
- **2026-12-29 20Z** — [glwu_20261229_20Z_review.json](glwu_20261229_20Z_review.json) (source commit: `ac2b265794fd2fe350a5bee72c14e6742b776b37`)
- **2026-12-29 21Z** — [glwu_20261229_21Z_review.json](glwu_20261229_21Z_review.json) (source commit: `3a0b75caba1d08bea6fd69f4a8aa0340351e598f`)
- **2026-12-29 22Z** — [glwu_20261229_22Z_review.json](glwu_20261229_22Z_review.json) (source commit: `b797cf4e5640ae81ba15235b457d44af602efa0c`)
- **2026-12-29 23Z** — [glwu_20261229_23Z_review.json](glwu_20261229_23Z_review.json) (source commit: `ea2db402e5e173e68832beb5ab0a4778ddfc70b9`)
- **2026-12-30 00Z** — [glwu_20261230_00Z_review.json](glwu_20261230_00Z_review.json) (source commit: `c63b78993d3ffcc5079125444f8cfdc186c863dc`)
- **2026-12-30 01Z** — [glwu_20261230_01Z_review.json](glwu_20261230_01Z_review.json) (source commit: `d1186344e65e425e825a722b3b8cdd89448be11a`)
- **2026-12-30 02Z** — [glwu_20261230_02Z_review.json](glwu_20261230_02Z_review.json) (source commit: `0dc6bc6df33bcdeebbe80162d6d210fedf37f9f1`)
- **2026-12-30 03Z** — [glwu_20261230_03Z_review.json](glwu_20261230_03Z_review.json) (source commit: `4c3e265d50f03b2ed9349425d9acd846b9908941`)
- **2026-12-30 04Z** — [glwu_20261230_04Z_review.json](glwu_20261230_04Z_review.json) (source commit: `33933679aaae98c82ea2d0219ce4d2b72439bdca`)
- **2026-12-30 05Z** — [glwu_20261230_05Z_review.json](glwu_20261230_05Z_review.json) (source commit: `cccda35d6b7377837bfc44c7a10338a73b310f84`)
- **2026-12-30 06Z** — [glwu_20261230_06Z_review.json](glwu_20261230_06Z_review.json) (source commit: `6fd40e7d0358b22d8c9a0cd87e014c01028fa9eb`)

## Data notes

- 13 hourly model cycles; each retains 25 forecast-hour frames.
- Each review file is spatially subset to the Lake Champlain regional box (43.65–44.95°N, 73.55–73.05°W) and every second source point is retained to keep the files manageable.
- The original full-resolution JSON can be recovered from the source commit listed above at `outputs/champlain_wind_forecast.json`.
- This is the GLWU surface-wind component only. Radar, observed snowfall, temperature profiles, and other fields must be archived separately for a complete case review.
