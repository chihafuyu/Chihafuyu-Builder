<h1 align="center">🛠️ Chihafuyu Builder</h1>

<p align="center">
  <em>Automated APK downloading and patching on GitHub Actions for Morphe-ecosystem patches.</em>
</p>

---

## 🚀 Quick Start

1. **Set up once** — create your copy, generate a keystore, and add the required GitHub Secrets (at least one malware scanner key is mandatory). See [FAQ §18](FAQ.md).
2. **Run a patcher** — open the **Actions** tab, choose an ecosystem patcher workflow, and click **Run workflow**.
3. **Pick your apps** — use `all`, a comma-separated list, or the per-app checkboxes. Signed APKs land in the run artifacts, GitHub Releases, HuggingFace, and/or Telegram depending on the upload toggles.

New here? Everything else — dispatch options, customizing ecosystems, source-vault sync, Termux builds, and troubleshooting — lives in the [FAQ](FAQ.md).

## 🌐 Web UI

A lightweight dashboard in [`docs/`](docs) (served via GitHub Pages) lets you pick apps in the browser and dispatch patcher workflows with your own token. Setup: [FAQ §24](FAQ.md).

## ✨ Features

- **Multi-source downloads** — Direct, GitHub, HuggingFace vault, APKMirror (via FlareSolverr), Archive.org, APKPure, and Google Play fallback chain.
- **Split/bundle support** — XAPK/APKM/APKS handling with per-app version and version-code pinning.
- **Dynamic patch options** — `options.json` generated per app from the ecosystem configs.
- **Patch tracks** — Stable, Pre-release/Experimental, Custom Local bundles, and upstream CI test artifacts.
- **Source vault & artifact mirroring** — cache originals on HuggingFace for Tier 0 and mirror upstream `.mpp` releases and changelogs.
- **Hardened by default** — HTTPS-only sources, package/version verification of every download, and fail-fast when no malware scanner is configured.

## 📱 Supported Apps

Apps are defined per ecosystem in [`ecosystem/<name>.json`](ecosystem), with on/off toggles in [`config/apps-<name>.toml`](config). See the [FAQ](FAQ.md) for app selection and customization.

## 🙏 Credits & Acknowledgments

This project builds on work from the following developers:

- [**Morphe**](https://github.com/MorpheApp) — Patching CLI and base ecosystem. Licensed under GPLv3.
- [**crimera**](https://github.com/crimera) — APKMirror bypass technique (header spoofing and Referer injection). Licensed under GPLv3.
- [**j-hc**](https://github.com/j-hc) — Archive.org downloader logic. Licensed under GPLv3.
- [**rushiforai**](https://github.com/rushiforai) — WAF/Turnstile detection, Bing fallback, and scraping logic (APKMirror regex and Uptodown validation) from `helper-for-morphe`. Licensed under GPLv3.
- [**apkeep**](https://github.com/EFForg/apkeep) — Google Play and APKPure download mechanism. Licensed under MIT.
- [**gplay-apk-downloader**](https://github.com/alltechdev/gplay-apk-downloader) — Google Play `versionCode` fallback downloader mechanism. Licensed under GPLv3.
- [**NagramX**](https://github.com/risin42/NagramX) — Original inspiration and base logic for automating Telegram uploads via GitHub Actions. Licensed under GPLv3.
- [**Morphe Community Patches**](https://morphe-patches.software/) — Community patches featuring a wide variety of apps. Copyright Morphe (not licensed under open-source terms).

## 📄 License

Distributed under the **MIT License**.

**Copyright (c) 2026 chihafuyu**

> You are free to use, modify, and distribute this tool for any purpose, as long as you keep the original copyright notice above. Provided _"as is"_, without warranty of any kind. Use it at your own risk.
