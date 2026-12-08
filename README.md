<h1 align="center">🛠️ Chihafuyu Builder</h1>

<p align="center">
  <em>An automated, highly modular APK downloading and patching pipeline running natively on GitHub Actions. Designed as a customizable template for any patch ecosystem.</em>
</p>

---

## 📖 About

**Chihafuyu Builder** is a GitHub Actions–driven pipeline that fetches APKs from multiple sources and patches them using a compatible CLI. It's built around modularity, so you can fork it or use it as a template to run your own cloud-based APK factory for any patch ecosystem — without writing a single line of Python.

## ✨ Features

- 🤖 **Automated & Parallelized Workflow** — Trigger patching straight from GitHub Actions, with matrix concurrency scoping to prevent CI bottlenecks.
- 🎛️ **Granular Dispatch Controls** — Patch specific apps or an entire ecosystem, then route output to GitHub Releases, a Telegram channel, or both.
- 📥 **Multi-Tier Smart Downloader** — Aggressive fallback chain across Direct URLs, GitHub Releases, HuggingFace, APKMirror, Archive.org, APKPure, and Google Play Store. Backed by a local **FlareSolverr Docker microservice** to seamlessly bypass Cloudflare WAF and Turnstile inside GitHub Actions.
- 🛡️ **Security Hardened** — Enforces strict HTTPS validation, fails fast if no malware scanners are configured, and runs third-party tools in a credential-free sandbox.
- 📦 **Split/Bundle Support** — Pulls XAPK/APKM bundles when patches require them (e.g., Google apps), with dynamic segment matching for exact version accuracy.
- 🗄️ **Source Vault Sync** — Optional manual workflow that archives original APK/APKS/XAPK/APKM files to a separate HuggingFace dataset using the exact Tier 0 filenames, then prunes superseded versions after a successful replacement upload.
- ⚙️ **Dynamic Options Injection** — Generates and modifies `options.json` on the fly to apply custom patch preferences and locale stripping.
- 📁 **Local Patch Support** — Use custom patch bundles directly from your repository.
- 🧪 **Upstream Test Builds** — Fetch the newest Morphe or Piko CI `.mpp` artifact directly from GitHub Actions, with SHA-256 verification when the artifact exposes a digest.
- 🚀 **Seamless Distribution** — Signs finished APKs and uploads them to GitHub Releases and private Telegram channels via session strings.

## 🚀 How to Use This Template

### 1. Create Your Repository

Click **Use this template** at the top of this repository to create your own copy.

### 2. Generate Your Custom Keystore

To sign your patched APKs, you'll need a cryptographic keystore. Helper scripts are included for Linux/macOS/WSL (`generate_keystore.sh`) and Windows PowerShell (`generate_keystore.ps1`).

**Linux / macOS / WSL:**

1. Open a terminal in the repository folder.
2. Grant execution permission:
   ```bash
   chmod +x generate_keystore.sh
   ```
3. Run it:
   ```bash
   ./generate_keystore.sh
   ```

**Windows (PowerShell):**

```powershell
.\generate_keystore.ps1
```

Follow the interactive prompts to set your alias, password, and distinguished name (DNAME). Either script produces a `.keystore` file and a single-line Base64 text file (`custom_keystore_base64.txt`) ready for GitHub Secrets.

### 3. Generate a Telegram Session String (Optional)

To auto-upload patched APKs to Telegram via a user account (instead of a bot token), you'll need a session string.

1. Ensure **Python 3.12 or newer** is installed (CI runs Python 3.14).
2. Install Kurigram (the maintained Pyrogram fork used by `.github/scripts/tg_upload.py` and `generate_session.py`):
   ```bash
   pip install kurigram
   ```
3. Run the script:
   ```bash
   python generate_session.py
   ```
4. Enter your `API_ID` and `API_HASH` (available at `https://my.telegram.org/`).
5. Follow the Telegram login steps in the terminal.
6. Copy the session string immediately.

### 4. Set Up GitHub Secrets

Configure the following secrets at **Settings → Secrets and variables → Actions**:

| Secret | Description |
| :--- | :--- |
| `GH_PAT` | Personal Access Token used by `auto-update-configs.yml` and `convert-to-text-based.yml` to open PRs |
| `GEMINI_API_KEY` | Google Gemini API key for the automated PR code reviewer |
| `KEYSTORE_BASE64` | Contents of `custom_keystore_base64.txt` from Step 2 (optional; falls back to Morphe's default keystore only when omitted entirely. If set, `KEYSTORE_ALIAS` and `KEYSTORE_PASSWORD` must also be set — partial configuration fails fast instead of silently signing with the default key) |
| `KEYSTORE_ALIAS` | Keystore alias chosen during generation (required together with `KEYSTORE_BASE64` and `KEYSTORE_PASSWORD`) |
| `KEYSTORE_PASSWORD` | Keystore password chosen during generation (required together with `KEYSTORE_BASE64` and `KEYSTORE_ALIAS`) |
| `KEYSTORE_SIGNER_NAME` | Signer name passed to the CLI (optional; only used alongside a custom keystore) |
| `PLAY_EMAIL` | Google Play account email for APK fetching |
| `PLAY_AAS_TOKEN` | Google Play AAS token for authentication |
| `DEVICE_PROPERTIES_B64` | Base64-encoded device properties for Play Store emulation |
| `VT_API_KEY` | VirusTotal API key for scan verification |
| `HA_API_KEY` | HybridAnalysis API key |
| `MD_API_KEY` | MetaDefender API key |
| `HF_DATASET_ID` | HuggingFace dataset that receives **patched** APKs |
| `HF_TOKEN` | HuggingFace token for patched-output uploads; also the fallback token for the source vault |
| `HF_SOURCE_TOKEN` | Optional dedicated HuggingFace token for the source vault (falls back to `HF_TOKEN`) |
| `HF_SOURCE_DATASET_ID` | Optional source-vault dataset override; when blank, each app uses `{hf_user}/{archive_id}`. Patcher workflows forward this secret to the core engine, and the vault workflow reads it directly |
| `PATCH_SOURCE_TOKEN` | Fine-grained PAT with **Actions: Read** on the upstream patch repository; required for the `Test Artifact` patches track |
| `API_ID` | Telegram API ID from my.telegram.org |
| `API_HASH` | Telegram API hash from my.telegram.org |
| `BOT_TOKEN` | Telegram bot token for bot-mode uploads (takes precedence over `SESSION_STRING` when set) |
| `SESSION_STRING` | Telegram session string from Step 3 for user-account uploads |
| `CHAT_ID` | Target Telegram channel/group ID or private invite link |

> **⚠️ CRITICAL:** You **must** provide at least one of `VT_API_KEY`, `HA_API_KEY`, or `MD_API_KEY`. The pipeline will fail-fast and abort if no malware scanners are configured.

### 5. Customize Ecosystems

Edit the JSON files under `ecosystem/` (e.g., `arandomhooman.json`, `byehi98.json`) to add, remove, or modify tracked applications.

**For Termux local builds:** if your ecosystem uses complex matrices (like `Piko` or `SysAdminDoc`), place split `JSON` files in `ecosystem` directory and register them in `repo_map.json`. The Termux script parses this map to build its interactive menu.

**Upstream mirror fallback:** the auto-update config workflow reads `repo_map.json`. Add `fallback_urls` to an ecosystem entry to retry a mirror when the primary source is unavailable. Each entry can be a full raw JSON URL or a normal repository URL; repository URLs are expanded automatically for GitHub, GitLab, and Forgejo/Gitea hosts such as `codeberg.org` and `git.kvkdns.org`. Adding another mirror now only needs a `repo_map.json` edit. `kveld9` and `kveld9-extra` use Codeberg as primary with `git.kvkdns.org` as a mirror fallback.

**Non-GitHub patch releases:** `repo_url` accepts either `owner/repo` (GitHub) or a full `https://host/owner/repo` URL. GitHub keeps using its Releases API; other HTTPS hosts are treated as Gitea/Forgejo and read `/api/v1/repos/{owner}/{repo}/releases`. `patches_track: Experimental` (an alias of `Pre-release`) selects releases marked pre-release and falls back to `Stable` with a warning when none exist, while `Stable` selects non-prerelease releases. Non-`Stable` `patches_track` runs enable `--force` automatically when the bundle does not already list the target version. `hoodles`, `kveld9`, and `kveld9-extra` use this to download their `.mpp` bundles directly from Codeberg.

**Legitimate upstream downgrades:** the auto-update config workflow never lowers an app's `stable` version, so a degraded or lagging upstream list cannot regress a config — that is what keeps `piko`'s `twitter-newx` pinned at its manually tracked release while upstream's `patches-list.json` still reports an older one. When upstream deliberately rolls a release back (hxreborn dropped the crashing `3way` 3.1.1 in favour of 3.1.0), set `"allow_downgrade": true` on that app entry and the workflow follows it, syncing `version_codes` to the rolled-back build.

**Matrix workflows need manual app entries:** `piko` and `SysAdminDoc` do not use the standard checkbox/text app selection — they build a hardcoded matrix in their workflow files. New apps for those two ecosystems must be added to the matrix by hand; the auto-update workflow's YAML sync only handles standard checkbox and text-input workflows.

**Custom Local availability:** the `Custom Local` patches track reads `Custom-Patches/<ecosystem>-custom.mpp` (always lowercase) from this repository. Only `ginDoki19`, `hoodles`, `hxreborn`, `kveld9`, `kveld9-extra`, `morphe`, and `piko` ship such a file today; for every other ecosystem the track fails fast with "Custom patch not found" until you commit your own bundle under that (lowercase) name.

### 6. Fill the Source Vault (Optional)

Tier 0 can serve cached **original** artifacts from HuggingFace. The **Fetch Googlag Apps (Source Vault)** workflow fills that cache manually. It never patches, signs, or generates `options.json`, and it writes to a dataset separate from `HF_DATASET_ID` (the patched-output dataset). By default it keeps one version per package and removes the superseded file only after the replacement upload succeeds.

#### How apps are selected

Each ecosystem uses two files:

| File | Role |
| :--- | :--- |
| `config/apps-<ecosystem>.toml` | Download switch. Only apps marked `true` are processed; `false` is ignored. |
| `ecosystem/<ecosystem>.json` | Package name, `stable`/`beta` version, `archive_id`, and scraper hints. |

`APKMirror` variants can be ranked per app with `apkm_variants`. Each entry may set `arch`, `android`, and/or `dpi`; entries are tried in order, and rows matching no entry remain available as a last resort. Reddit, for example, prefers `universal` on Android 12L+ before `arm64-v8a` on Android 10+.

Leave **App keys** blank (or use `all`) to follow the TOML: every entry set to `true` in `config/apps-<ecosystem>.toml` is planned and `false` entries are skipped. To narrow the TOML selection for one run, use a comma-separated list such as `1weather,acalendar` or `hxreborn/1weather`.

#### Run the workflow

1. Open **Actions → 📂 Fetch Googlag Apps (Source Vault) → Run workflow**.
2. Set **Ecosystems** to one ecosystem (for example `hxreborn`) or `all`.
3. Leave **App keys** blank to use every `true` app in the selected TOML, or enter an explicit override.
4. Run once with **Dry run** enabled to review the plan and counts.
5. Run again with **Dry run** disabled to download, verify, and upload.

Useful inputs:

| Input | Behavior |
| :--- | :--- |
| `version_selection` | `stable` or `beta`; an explicit `custom_version` pin wins. |
| `download_source` | `auto` tries Google Play first, then APKMirror. |
| `limit` | Maximum unique artifacts to attempt after already-present files are skipped; `0` means no limit. |
| `custom_version` | Optional `app=version` pins, for example `1weather=13.1.0`. A single value without `=` applies globally. |
| `hf_dataset` | Optional single dataset override. Blank uses each app's `{hf_user}/{archive_id}` repo. |
| `dry_run` | Prints the plan only; no downloads, uploads, scanners, or credentials needed. |
| `force` | Re-downloads even when the same filename already exists in the vault. |
| `prune_old_versions` | Enabled by default. After a new artifact uploads successfully, removes older artifacts of the same package in the same dataset. Disable it to keep multiple versions. |
| `no_upload` | Downloads and verifies locally without uploading. |
| `keep_files` | Keeps staged files after upload, or after `no_upload`. Files whose upload fails are also left in place for inspection |
| `strict` | Fails a real run when any selected app cannot be vaulted. |

#### Safety guarantees

- **Play is primary; APKMirror is fallback.** `apkeep` fetches the latest Play version, so the downloaded artifact's embedded `versionName` is verified. When it does not match the pinned target (or Play fails via `apkeep`) and `version_codes` defines an integer code for the target architecture, `GooglePlayScraper` falls back to `alltechdev/gplay-apk-downloader` (`-v <versionCode>`) and verifies its `versionName` too. If the target version still cannot be verified, the mismatched artifact is discarded and APKMirror is tried in `auto` mode. A mismatched file is never renamed to the target version.
- **Original containers are preserved.** Files stay APK, XAPK, APKM, or APKS; they are not unwrapped, patched, signed, or relabeled.
- **Tier 0 naming is exact.** Files use `vault_filename()` (`package_version.ext`), so the patcher can find them later.
- **Existing files are skipped.** Without `force`, the workflow checks the vault inventory before applying `limit`, which lets repeated bounded runs keep advancing.
- **Pruning is post-upload and metadata-driven.** Uploads are batched; a failed upload leaves every old remote version untouched (locally staged files are cleaned up unless `keep_files` is set). Only after a replacement upload succeeds are other files whose `vault_manifest.json` entry has the same `package` removed. Filename prefixes are never trusted for ownership, so `com.foo` cannot accidentally delete `com.foo_bar`. Files without manifest metadata, versions targeted by the same run, and unrelated packages are left alone.
- **A failed or unreadable manifest disables pruning.** The workflow will not guess which files belong to an app, and it merges new entries instead of replacing the existing manifest.
- **No guessing.** An enabled app with `"stable": ["any"]` or no concrete version is reported as failed. Add a pin through `custom_version` or set a concrete version in the ecosystem JSON.

> **Pruning warning:** the version selected by the run is treated as current. If you pin an older version with `custom_version` while a newer file is already in the vault, the newer file is considered superseded. Set `prune_old_versions=false` when you intentionally keep multiple versions of the same package.
>
> Pruning only runs after a replacement upload. If the target file is already present, the workflow reports `already_present` and leaves old files in place; use `force=true` to re-upload the current target and prune, or wait for the next version.

A real run needs `HF_SOURCE_TOKEN` (or `HF_TOKEN`) and at least one malware scanner (`VT_API_KEY`, `HA_API_KEY`, or `MD_API_KEY`). Play credentials are needed for Google Play downloads; without them, `auto` uses APKMirror only and `google_play` alone fails. The workflow starts FlareSolverr automatically for APKMirror. Its image is resolved to the upstream digest and cached by digest, so repeat runs reuse it until a new image is published. Full results are saved as the `vault-sync-summary` artifact.

#### Source vault vs. patched output

| | Source vault | Patched output |
| :--- | :--- | :--- |
| Workflow | Fetch Googlag Apps (Source Vault) | Ecosystem patcher workflows |
| Contents | Original APK/APKS/XAPK/APKM | Patched, signed APKs |
| Dataset | `HF_SOURCE_DATASET_ID`, or per-app `{hf_user}/{archive_id}` | `HF_DATASET_ID` |
| Naming | Tier 0 `package_version.ext` | Patcher output names |

Keep the two datasets separate. Pointing `hf_dataset` or `HF_SOURCE_DATASET_ID` at `HF_DATASET_ID` would mix original and patched files in one repository.

You can also run the same logic locally:

```bash
python .github/scripts/vault_sync.py --ecosystems hxreborn --apps all --dry-run
python .github/scripts/vault_sync.py --ecosystems hxreborn --apps all --limit 10 --prune-old-versions
```

#### Sync Ecosystem Artifacts (`📦 Fetch Ecosystem Artifacts`)

Run **Actions → 📦 Fetch Ecosystem Artifacts → Run workflow** manually when you want to mirror upstream release artifacts into the HuggingFace dataset (`HF_SOURCE_DATASET_ID`, defaulting to `chihafuyu/ZeNiX`) under `Patches/`:

- **Ecosystem patch bundles (`.mpp`):** Reads every repository in `repo_map.json` (GitHub, Gitea/Forgejo, and repo-level `fallback_urls`), downloads the latest published **stable** and **dev** (`prerelease`) `.mpp` release bundles, and uploads them to `Patches/<ecosystem>/`.
- **Companion tools:** Also fetches the latest **stable** and **dev** releases of [`MorpheApp/morphe-desktop`](https://github.com/MorpheApp/morphe-desktop/releases) (`Patches/morphe-desktop/*.jar`) and all `.apk` variants of [`MorpheApp/MicroG-RE`](https://github.com/MorpheApp/MicroG-RE/releases) (`Patches/MicroG-RE/*.apk`).
- **Scoped pruning & isolated manifest:** Tracks synced files in `Patches/artifacts_manifest.json` so root original APKs and `vault_manifest.json` are never modified. Superseded older versions of a source and track are removed only after all replacement files for that track upload successfully.
- **Release changelogs:** The release body of each mirrored stable/dev release is saved as markdown — per source at `Patches/<name>/changelogs-stable.md` / `changelogs-dev.md` in the dataset (not manifest-tracked, so pruning never deletes them), and aggregated into local `changelogs-stable.md` / `changelogs-dev.md` files that the workflow also uploads as the `ecosystem-artifacts-changelogs` artifact. Only tracks whose assets actually landed in the dataset (uploaded, already synced, or downloaded locally) get a changelog entry.

You can also run it locally:

```bash
python .github/scripts/artifact_sync.py --ecosystems all --tools all --dry-run
python .github/scripts/artifact_sync.py --ecosystems morphe,vortexnode --tools all --no-upload --keep-files
```

### 7. Local Build (Termux / Android)

Patch directly on an Android device without depending on GitHub Actions limits. The Termux builder supports dynamic matrix routing via `repo_map.json` (including `fallback_urls`, Gitea/Forgejo releases such as `codeberg.org` and `git.kvkdns.org`, and `Pre-release` → `Stable` fallback), anti-cache corruption, and GitHub API rate-limit bypass.

#### Quick Start

Open Termux and run:

```bash
apt update && apt full-upgrade -y && apt install curl -y && \
  bash <(curl -sL https://raw.githubusercontent.com/chihafuyu/Chihafuyu-Builder/main/termux-patch.sh)
```

#### Create a Shortcut (Recommended)

Register `chihafuyu` as a one-word command:

```bash
echo 'alias chihafuyu="bash <(curl -sL https://raw.githubusercontent.com/chihafuyu/Chihafuyu-Builder/main/termux-patch.sh)"' >> ~/.bashrc
source ~/.bashrc
```

From then on, just type `chihafuyu` in Termux to start patching.

#### Bypass GitHub API Rate Limits (Optional)

Anonymous GitHub API requests are capped at 60 per hour. A classic personal access token (no scopes required) raises this to 5,000 per hour. Generate one at [GitHub Developer Settings](https://github.com/settings/tokens) and store it once:

```bash
echo 'export GITHUB_TOKEN="your_ghp_token_here"' >> ~/.bashrc && source ~/.bashrc
```

### 8. Use Upstream Test Builds (Optional)

Some patch repositories publish CI-only `.mpp` bundles as GitHub Actions artifacts instead of releases. The `patches_track` input accepts `Test Artifact` for those:

- It reads the newest successful `build_pull_request.yml` run on the `dev` branch of the ecosystem's `repo_url`.
- Only runs whose head repository is `repo_url` itself are eligible, so fork pull-request artifacts are ignored.
- If the newest runs have no unexpired artifact, it checks older successful runs.
- It accepts a ZIP artifact containing an `.mpp` member (Piko's `patches-bundle`) or a raw `.mpp` artifact (Morphe).
- The artifact is checked against GitHub's SHA-256 digest before use when the artifact exposes one; older artifacts without a digest are accepted with a warning.

Piko exposes this as **Patches Track → Test Artifact**.

GitHub does not allow the built-in `GITHUB_TOKEN` to read another repository's artifacts. Add a `PATCH_SOURCE_TOKEN` repository secret: a fine-grained PAT with **Actions: Read** access to the upstream public repository. Without it, `Test Artifact` stops with a clear error.

If you do not want to manage a PAT, use `Pre-release` (or its `Experimental` alias). Piko publishes `v*-dev.*` prereleases with `.mpp` assets, but released builds can lag behind the newest CI build.

> Test builds can target newer app versions than the pins in `ecosystem/piko.json`. If patching fails with an unsupported-version error, update the ecosystem version or switch to `Pre-release`/`Stable`.

## 🙏 Credits & Acknowledgments

This project builds on work from the following developers:

- [**Morphe**](https://github.com/MorpheApp) — Patching CLI and base ecosystem. Licensed under GPLv3.
- [**crimera**](https://github.com/crimera) — APKMirror bypass technique (header spoofing and Referer injection). Licensed under GPLv3.
- [**j-hc**](https://github.com/j-hc) — Archive.org downloader logic. Licensed under GPLv3.
- [**rushiranpise**](https://github.com/rushiranpise) — WAF/Turnstile detection, Bing fallback, and scraping logic (APKMirror regex and Uptodown validation) from `helper-for-morphe`. Licensed under GPLv3.
- [**apkeep**](https://github.com/EFForg/apkeep) — Google Play and APKPure download mechanism. Licensed under MIT.
- [**gplay-apk-downloader**](https://github.com/alltechdev/gplay-apk-downloader) — Google Play `versionCode` fallback downloader mechanism. Licensed under GPLv3.
- [**NagramX**](https://github.com/risin42/NagramX) — Original inspiration and base logic for automating Telegram uploads via GitHub Actions. Licensed under GPLv3.
- [**Morphe Community Patches**](https://morphe-patches.software/) — Community patches featuring a wide variety of apps. Copyright Morphe (not licensed under open-source terms).

## 📚 FAQ

Questions or errors? Check the [FAQ page](FAQ.md) for the full list of supported apps and troubleshooting steps.

## 📄 License

Distributed under the **MIT License**.

**Copyright (c) 2026 chihafuyu**

> You are free to use, modify, and distribute this tool for any purpose, as long as you keep the original copyright notice above. Provided _"as is"_, without warranty of any kind. Use it at your own risk.
