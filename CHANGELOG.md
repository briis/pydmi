# Changelog

All notable changes to `pydmi-weather` are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.7.0] - 2026-12-30

### Added
- Radar: `history` sets how far back `radar.frames` goes, up to 6 hours (default 1 hour).

### Changed
- Radar frames are kept compressed in memory. `RadarFrame.raw` is now read-only.
- Older radar files are fetched up to 6 at a time (was 4).

## [0.6.0] - 2026-12-29

### Added
- **Rain radar** near a location, from DMI's Radar Data API: `pydmi.radar.DMIRadar` and `pydmi.radar_async.DMIRadarAsync`. Gives the rain rate at the location, distance and direction to the nearest rain (within 100 km), the speed and direction of the rain, and when it is expected to arrive (up to 2 hours ahead).
- `radar.frames` holds the radar images of the last hour, and `radar.forecast_frames()` the next hour extrapolated from the motion, for drawing a map.
- New optional install `pydmi-weather[radar]`, which adds `numpy` and `pyfive`. The other clients do not need them. `pyfive` is kept below 1.3, because newer versions need `numcodecs`, which has no ready-made build for Home Assistant OS.

## [0.5.0] - 2026-11-09

### Added
- **Lightning** strikes near a location, from DMI's Lightning Data API: `DMILightning` and `DMILightningAsync`. Strikes within a radius (default 50 km) during the last hour, with counts for 1 hour and 10 minutes, and the nearest and latest strike with distance, bearing and current.

### Changed
- The ensemble request (chance of precipitation) may take up to 60 seconds, and a warning is only logged after 3 failures in a row.

## [0.4.0] - 2026-11-09

### Added
- **Observations** from DMI's weather stations: `DMIObservations` and `DMIObservationsAsync`. For each measurement, the nearest active Synop station that measures it (within 50 km) is used. Each value carries its station, distance and time. Values older than one hour count as missing.

## [0.3.1] - 2026-11-09

### Added
- `probability_pending`: true while the chance of precipitation is wanted but not yet available.

### Changed
- The ensemble is fetched at most once an hour and reused between forecast updates, 2 seconds after the forecast request.

### Fixed
- The chance of precipitation could stay empty until the next update when DMI answered "Server is busy" (HTTP 429). Only the ensemble is now retried, after 5 minutes.

## [0.3.0] - 2026-11-09

### Added
- **Chance of precipitation** (`precipitation_probability_pct`) per hour and day: the chance of at least 0.1 mm, from DMI's ensemble forecast. One extra request per update; turn it off with `include_precipitation_probability=False`.

## [0.2.1] - 2026-11-09

### Changed
- An hour needs at least 0.3 mm of precipitation to get a rain or snow condition (was 0.1 mm), matching dmi.dk.

### Fixed
- The current condition could be *rainy* while the same hour in the forecast was *cloudy*. Both now use the same rounded amount.

## [0.2.0] - 2026-11-09

### Changed
- `Forecast.current()` interpolates between the two hourly steps around now. Use `current(interpolate=False)` for the hourly step unchanged.

## [0.1.1] - 2026-11-09

### Added
- First release: sync (`DMIForecast`) and async (`DMIForecastAsync`) clients for DMI's HARMONIE DINI forecast, with hourly and daily values, Home Assistant condition strings, caching and back-off when DMI is busy.

[Unreleased]: https://github.com/briis/pydmi/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/briis/pydmi/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/briis/pydmi/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/briis/pydmi/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/briis/pydmi/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/briis/pydmi/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/briis/pydmi/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/briis/pydmi/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/briis/pydmi/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/briis/pydmi/releases/tag/v0.1.1
