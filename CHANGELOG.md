# Changelog

## Unreleased

### Changed

- Demand charges are worked out from the half-hour readings, so they match how
  SAPN measures demand, instead of from hourly energy. Costs for meters with a
  demand charge are fetched again from SAPN once to get them.
- Demand charges can be limited to some months, measured as a daily average
  over their times, and given a minimum.

## 1.3.0

### Added

- Cost schedules can hold other fixed charges (per day or per month), demand
  charges (per kVA, with a power factor), and a GST switch, so a schedule can
  cover a whole bill.
- Cost schedules can be imported from a pasted JSON file.

## 1.2.1

### Added

- Rates in a cost schedule can be edited.

### Changed

- The supply charge is labelled as dollars per day.

## 1.2.0

### Added

- Cost schedules. For each meter, add rates for peak, shoulder, off-peak,
  controlled load and solar feed-in, with time windows, weekday or weekend
  pricing, a price that changes after a daily kWh limit, and a daily supply
  charge. The integration writes cost statistics (compensation for solar) for
  the Energy dashboard and rebuilds them when the schedule changes.

### Changed

- The options now open with a menu: Meters and channels, or Cost schedules.

## 1.0.2

### Added

- When SAPN asks for a new password, Home Assistant shows a repair instead of
  a generic login error. Learn more opens the SAPN sign-in page, and Fix takes
  the new password, checks it with SAPN and saves it. Syncing resumes once
  sign-in works.

## 1.0.1

### Changed

- Meter devices link to the account device with `via_device_id`, replacing
  the deprecated `via_device`, which stops working in Home Assistant 2027.8.0.
  Home Assistant before 2026.8 keeps using `via_device`.

## 1.0.0

Complete rewrite. Existing entries must be deleted and added again; their
statistics are replaced by a fresh import of SAPN's full history under the
same statistic IDs.

### Fixed

- Read NEM12 timestamps as NEM time (UTC+10, no daylight saving) instead of
  Adelaide local time. Readings were 30 minutes late in winter and 30 minutes
  early in summer, and daylight-saving changeover days had merged or split
  hours.
- A missing or partially published day no longer stops a meter from
  importing newer days, and no longer pauses historical imports.
- Portal maintenance pages, expired sessions, and unexpected responses are
  retried with backoff instead of being treated as a rejected password, which
  stopped regular syncing until the user re-authenticated.
- Filling a gap or correcting a day rebuilds the running total from that day
  onwards, so the Energy dashboard no longer shows spikes or negative values.
- Estimated and substituted readings are re-requested until SAPN publishes
  final readings, so corrections reach Home Assistant.
- Readings in Wh or MWh are converted to kWh.

### Changed

- The portal client and NEM12 parser are built in. The integration has no
  Python requirements (no pandas or nemreader).
- Each sync signs in once and requests every missing day in 30-day chunks,
  instead of signing in once per day per meter.
- History imports automatically on setup, newest first, until SAPN has no
  more data.
- New channels that appear after setup are imported with default settings.
- Entities: a **Sync status** sensor, a **Latest data** date sensor per
  meter, and a **Sync now** button. Status details are no longer stored as
  large, recorded attributes.
- Diagnostics are available, with credentials, meter names, and NMIs removed.
- `tools/sapn_probe.py` checks the portal's behaviour with your own login.

## 0.3.3 and earlier

See the history of this file before 1.0.0.
