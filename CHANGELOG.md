# Changelog

## [1.8.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.7.0...v1.8.0) (2026-12-27)


### Features

* Post when a sustained-rate alert is over ([#52](https://github.com/JimmyMultani/omada-usage-monitor/issues/52)) ([2ac7365](https://github.com/JimmyMultani/omada-usage-monitor/commit/2ac736501e7fbf3e5d1f0b2c9e42dff6c0f11eb4))
* Snooze a client's usage alerts until a date ([#51](https://github.com/JimmyMultani/omada-usage-monitor/issues/51)) ([36f5755](https://github.com/JimmyMultani/omada-usage-monitor/commit/36f57555868a46305d8649e21b6833e7b8edff11))

## [1.7.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.6.0...v1.7.0) (2026-12-27)


### Features

* Alert when a known device moves to a different VLAN ([#48](https://github.com/JimmyMultani/omada-usage-monitor/issues/48)) ([229d6ab](https://github.com/JimmyMultani/omada-usage-monitor/commit/229d6ab0c08bc95bb4061e194e3a4ab1e2496212))
* Track the public IP behind another router with WAN_IP_HOSTNAME ([#49](https://github.com/JimmyMultani/omada-usage-monitor/issues/49)) ([008b7ec](https://github.com/JimmyMultani/omada-usage-monitor/commit/008b7ec51832c763f1a02f76382437f01bd94c38))

## [1.6.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.5.0...v1.6.0) (2026-12-25)


### Features

* Alert when a device on a watched VLAN goes offline ([#47](https://github.com/JimmyMultani/omada-usage-monitor/issues/47)) ([5cdd396](https://github.com/JimmyMultani/omada-usage-monitor/commit/5cdd3966d3a8bbfaf490698c50a581c730dae4cf))


### Bug Fixes

* bump python from `f7fe79c` to `9d944bb` ([#41](https://github.com/JimmyMultani/omada-usage-monitor/issues/41)) ([d9eaf4d](https://github.com/JimmyMultani/omada-usage-monitor/commit/d9eaf4da5ccb705588d4c85da14c7d0f0b714cba))

## [1.5.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.4.1...v1.5.0) (2026-12-21)


### Features

* Add quiet hours for sustained rate limits ([#40](https://github.com/JimmyMultani/omada-usage-monitor/issues/40)) ([1737a63](https://github.com/JimmyMultani/omada-usage-monitor/commit/1737a634b31ec4028203fc9c390054beca6a26e5))


### Bug Fixes

* bump python from `5862d97` to `612257d` ([#37](https://github.com/JimmyMultani/omada-usage-monitor/issues/37)) ([74b0d44](https://github.com/JimmyMultani/omada-usage-monitor/commit/74b0d44beb915c7ef4faaafdcaaa2d15ab2b8a2c))
* bump python from `612257d` to `f7fe79c` ([#39](https://github.com/JimmyMultani/omada-usage-monitor/issues/39)) ([47f7d6c](https://github.com/JimmyMultani/omada-usage-monitor/commit/47f7d6cef06eaa7e711e1644c8d7f7a04f43635f))

## [1.4.1](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.4.0...v1.4.1) (2026-11-14)


### Bug Fixes

* Update base image to Python 3.14.10 and unblock its Dependabot updates ([#35](https://github.com/JimmyMultani/omada-usage-monitor/issues/35)) ([28665c3](https://github.com/JimmyMultani/omada-usage-monitor/commit/28665c36b5c9f9dd498c7d07de925baaba0cc29c))

## [1.4.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.3.2...v1.4.0) (2026-10-24)


### Features

* Alert when the gateway's WAN IP changes or isn't the expected one ([#33](https://github.com/JimmyMultani/omada-usage-monitor/issues/33)) ([565b627](https://github.com/JimmyMultani/omada-usage-monitor/commit/565b6274e4fd415751fdb93a2ea6b873b5aa7a6f))

## [1.3.2](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.3.1...v1.3.2) (2026-10-23)


### Bug Fixes

* Round baseline alert ratios up so they never read as the limit ([#30](https://github.com/JimmyMultani/omada-usage-monitor/issues/30)) ([d0952ae](https://github.com/JimmyMultani/omada-usage-monitor/commit/d0952ae48d487523ff570ea96fd0c73d6c91edda))

## [1.3.1](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.3.0...v1.3.1) (2026-10-18)


### Bug Fixes

* Queue Discord messages so a failed post never resends or fails the poll ([#24](https://github.com/JimmyMultani/omada-usage-monitor/issues/24)) ([a91a232](https://github.com/JimmyMultani/omada-usage-monitor/commit/a91a232d0acb9d961eb68e2e01ffb9b402aac1a8))
* Run report-only when the thresholds file can't be read ([#26](https://github.com/JimmyMultani/omada-usage-monitor/issues/26)) ([7578419](https://github.com/JimmyMultani/omada-usage-monitor/commit/7578419e92fe2c40207efb9e7628914fd87bb220))

## [1.3.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.2.0...v1.3.0) (2026-10-15)


### Features

* Add --check-thresholds and --version, and log the version at startup ([#22](https://github.com/JimmyMultani/omada-usage-monitor/issues/22)) ([3ec6342](https://github.com/JimmyMultani/omada-usage-monitor/commit/3ec6342f31de42650d93c8bc502f10278ac89589))
* Alert when a client's daily usage is far above its usual day ([#19](https://github.com/JimmyMultani/omada-usage-monitor/issues/19)) ([308b526](https://github.com/JimmyMultani/omada-usage-monitor/commit/308b526d6e6e9baee3f9428d9ba3815b52da687f))

## [1.2.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.1.0...v1.2.0) (2026-10-12)


### Features

* Alert when a new device joins a watched VLAN ([#17](https://github.com/JimmyMultani/omada-usage-monitor/issues/17)) ([72d1f60](https://github.com/JimmyMultani/omada-usage-monitor/commit/72d1f60ff11eed86ee95e80dc23d973de7204afb))

## [1.1.0](https://github.com/JimmyMultani/omada-usage-monitor/compare/v1.0.0...v1.1.0) (2026-10-09)


### Features

* Add optional Prometheus metrics endpoint ([#11](https://github.com/JimmyMultani/omada-usage-monitor/issues/11)) ([527ffef](https://github.com/JimmyMultani/omada-usage-monitor/commit/527ffef79e263fcacd9e4bf68d03668e73b9941e))
* Validate thresholds file and run report-only without one ([#3](https://github.com/JimmyMultani/omada-usage-monitor/issues/3)) ([4377f73](https://github.com/JimmyMultani/omada-usage-monitor/commit/4377f7377acb2d952196f1979441e7ea51f38a0a))


### Bug Fixes

* bump python from 3.13-alpine to 3.14-alpine ([#13](https://github.com/JimmyMultani/omada-usage-monitor/issues/13)) ([8a62a33](https://github.com/JimmyMultani/omada-usage-monitor/commit/8a62a33f5203f5a91215b313f9470e54d45165e3))

## [1.0.0](https://github.com/JimmyMultani/omada-usage-monitor/releases/tag/v1.0.0) (2026-10-08)

### Features

* Per-client bandwidth monitor for TP-Link Omada controllers: polls the Open API client list, stores rates and rolling 24h totals in SQLite, and posts to a Discord webhook (dry run to stdout when no webhook is set).
* Alerts on sustained rates (3 consecutive polls over a limit) and rolling 24h totals, per VLAN with per-client overrides, with a 6h cooldown per client and alert type.
* Daily top-talkers and new-devices report, and an alert after 6 failed polls in a row.
* Multi-arch (`linux/amd64`, `linux/arm64`) image at `ghcr.io/jimmymultani/omada-usage-monitor`, running as non-root UID/GID 10001, with a heartbeat-based healthcheck.
