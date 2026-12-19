# ❓ Frequently Asked Questions (FAQ)

Welcome to the FAQ. If you run into trouble while using **Chihafuyu Builder**, you'll likely find the answer below. If not, open an issue or check the [README](README.md).

---

## 1. How do I patch multiple apps with specific "Custom" versions?

Select **Custom** in the `App Version Selection` dropdown, then use a `name=version` pair format in the **Custom App Version** field. Separate multiple apps with commas.

**Example:**

```text
twitter-newx=12.41.0-prod.01, instagram=452.1.0.53.64
```

Each app is matched by its key in the ecosystem JSON. Apps not listed fall back to their configured `stable` version.

---

## 2. How do I enable specific patch options (like `NewX: Clone` or `Theme`)?

Patch enablement is controlled through `options_override` inside the ecosystem-specific JSON files (e.g., `piko.json`, `kveld9.json`, `SysAdminDoc.json`). Maintainers can add any patch name under the target app:

```json
"options_override": {
    "Theme": {
        "enabled": true,
        "options": {
            "amoled": false
        }
    }
}
```

Any patch not listed in `options_override` keeps its built-in default. To disable a patch that's on by default, set `"enabled": false`. When one package carries multiple mutually incompatible patch sets in the same `.mpp` bundle (like legacy Twitter `12.19.1` alongside `NewX:`), apps can also set `allowed_patch_prefixes` and/or `allowed_patch_names` to force every non-matching patch to `"enabled": false`.

---

## 3. How do I use my own keystore to sign patched APKs?

By default, Morphe CLI signs patched APKs with an **auto-generated shared keystore**. That's fine for first-time installs, but if you want any of the following, you'll want your own:

- Install a new patched build **over a previously patched build** without uninstalling
- Keep a **consistent signature** across all your APKs
- Match the signature of a keystore you already use elsewhere

> **Important:** Android only allows an installed app to be updated by an APK signed with the **same key**. Switching keystores means you must uninstall the existing patched app first (which deletes its data).

### On GitHub Actions

Set these repository secrets (optional — if `KEYSTORE_BASE64` is omitted or empty entirely, the pipeline falls back to Morphe's default keystore with a warning; but if `KEYSTORE_BASE64` is set, `KEYSTORE_ALIAS` and `KEYSTORE_PASSWORD` must be set too, or the run fails fast instead of silently signing with the default key):

| Secret | Purpose |
| :--- | :--- |
| `KEYSTORE_BASE64` | Base64-encoded keystore file |
| `KEYSTORE_ALIAS` | Alias of the key entry inside the keystore |
| `KEYSTORE_PASSWORD` | Entry password |
| `KEYSTORE_SIGNER_NAME` | Signer name embedded in the APK signature |

See §18 below for the helper scripts (`./generate_keystore.sh` on Linux/macOS/WSL and `.\generate_keystore.ps1` on Windows PowerShell) that generate these.

### On Termux (Local)

Drop your keystore file into:

```text
/storage/downloads/Chihafuyu/
```

The script auto-detects it (checks `.jks`, `.keystore`, `.bks`, `.p12`, `.pfx` in that order). If you have multiple keystores or want explicit control, create a `keystore.txt` in the same folder:

```ini
path=/storage/downloads/Chihafuyu/my-key.jks
alias=myalias
store_password=
entry_password=mysecret
signer=MyApp
```

All fields are optional. Blank lines and lines starting with `#` are ignored.

### Credential resolution order

For every field, the script checks in this order:

1. **Environment variable** (`KEYSTORE_PATH`, `KEYSTORE_PASSWORD`, `KEYSTORE_ALIAS`, `KEYSTORE_STORE_PASSWORD`, `KEYSTORE_SIGNER`)
2. **`keystore.txt`** field
3. **Auto-detect** from `BASE_DIR` (path only)
4. **Interactive prompt** (entry password only)
5. **Morphe default** — alias `Morphe`, entry password `Morphe`, store password empty

### Supported formats

`.jks`, `.bks`, `.p12`, `.pfx`, and any file named `*.keystore`. Morphe detects the format **from the file contents**, not the extension, and signs with them as they are. Your original file is never modified.

> **Security tip:** If `keystore.txt` is readable by group/other users, the script warns you. Under `/storage/` you can't `chmod`, so consider keeping secrets in `$HOME` and pointing `path=` at the location — or supply credentials via environment variables instead.

---

## 4. Can I add my own apps to the patcher?

Yes — the patcher is fully modular. Add new apps by editing the appropriate ecosystem JSON file. Each app requires:

- A `package` name (e.g., `com.example.app`)
- A `search_term` for the downloader
- At least one entry under `stable` (or `beta`)
- Optional per-app overrides when needed: `force_arch`, `force_bundle`, `apkm_variants`, and `apkm_exclude`

The 7-tier smart downloader will attempt to fetch the APK from any of these sources in order: **Direct URL, GitHub Releases, HuggingFace, APKMirror, Archive.org, APKPure, and Google Play Store**.

Once added to a standard text-input ecosystem it can be dispatched immediately; checkbox ecosystems gain a selectable entry via the next auto-update PR. The two matrix workflows (`piko`, `SysAdminDoc`) build their app list from a hardcoded matrix instead, so new apps there must also be added to the workflow matrix by hand.

To archive the original artifact for the Tier 0 fallback, also set the app to `true` in `config/apps-<ecosystem>.toml` and run the [source vault workflow](#9-what-is-the-fetch-googlag-apps-source-vault-workflow).

---

## 5. What happened to the old `DMCA Trap` detection?

Earlier versions had a dedicated Uptodown DMCA-trap check. That tier and its detection were removed in a refactor; there is no Uptodown scraper in the current builder, and you should no longer see `[ERROR] FAILED: DMCA Trap`.

What protects you now: every download is verified as a valid APK container and checked against the expected package name and `versionName` before it can be patched. A stub or wrong file returned by any source is discarded and the next source is tried.

**Solutions if a source keeps returning unusable files:**

- Retry with a slightly **older or newer** version of the app.
- Wait a few days for the upstream source to publish a working APK.
- Try a different `download_source` in the workflow dispatch (e.g., `huggingface`, `apkmirror`, or `google_play`).

---

## 6. My patched Google app (YouTube, YouTube Music, etc.) crashes on startup

Patched Google apps require a **Google Play Services spoofing framework**. Without it, they crash instantly or refuse to sign in.

**Solution:** Install [microG-RE](https://github.com/MorpheApp/MicroG-RE/releases/latest) on your device and log in with your Google account **before** opening the patched Google app.

---

## 7. Why did the workflow skip an app with `[INFO] '{ctx.pkg}' resolves to 'Any'. Skipping (requires explicit version).`?

Some apps (system apps, highly fragmented bundles, region-specific builds) are marked with `"stable": ["Any"]` in the JSON config because their versions vary too widely to pin. The automated scraper skips them by default to avoid downloading the wrong architecture.

**Solution:** Provide an explicit version through the **Custom App Version** field (see [Q1](#1-how-do-i-patch-multiple-apps-with-specific-custom-versions)). Example:

```text
some-app=1.2.3
```

---

## 8. How do I select apps in large ecosystems like `arandomhooman` and `rushiforai`?

Because these ecosystems track dozens of apps, the dispatch form uses a **text input** instead of individual checkboxes (to stay under GitHub Actions input limits).

The authoritative app list is `config/apps-{ecosystem}.toml`; this FAQ does not duplicate it.

- Typing `all` in the **Apps to patch** field reads that TOML and processes every app marked `true`.
- To process specific apps without changing the TOML, paste a comma-separated list of keys from that file.

**Example:**

```text
finch, poweramp, webtoon
```

The dispatch form hints at this format as `(eg: <app-key>,<app-key>)`. The angle-bracket parts are placeholders, not text to type literally: replace each `<app-key>` with a real app key copied from `config/apps-<ecosystem>.toml` (the same keys used in `ecosystem/<ecosystem>.json`), separated by commas and nothing else — no brackets, no quotes:

```text
1weather,acalendar
```

Copy each key exactly as written in the TOML. If a key is wrong or belongs to another ecosystem, the run stops and prints the valid keys for that ecosystem. Listing the same key twice is harmless — duplicates are processed only once.

> In the source-vault workflow, a blank **App keys** field is equivalent to `all`. See [Q10](#10-do-i-have-to-list-every-app-in-app-keys-for-the-source-vault).

---

## 9. What is the "Fetch Googlag Apps (Source Vault)" workflow?

It is a **manual-only** workflow that archives original app artifacts into a HuggingFace dataset used as the Tier 0 fallback source. It does **not** patch, sign, generate `options.json`, or publish patched output.

Run it after changing ecosystem configs when you want the vault to contain the new or updated originals. It is intentionally separate from the ecosystem patcher workflows, and it writes to a different dataset from `HF_DATASET_ID`. See §20 below for the full input reference.

---

## 10. Do I have to list every app in "App keys" for the source vault?

No. Leave **App keys** blank, or enter `all`, to follow the selected ecosystem's TOML:

- `true` → download the app
- `false` → ignore the app

The ecosystem JSON still supplies the `package`, `stable`/`beta` version, `archive_id`, and scraper hints. For example, running a dry run for `hxreborn` with blank **App keys** plans only the entries marked `true` in `config/apps-hxreborn.toml` and skips the rest.

To narrow the TOML selection for one run, enter specific keys:

```text
1weather,acalendar
```

or ecosystem-qualified keys:

```text
hxreborn/1weather,hxreborn/acalendar
```

The app filter can narrow the selection, but it cannot enable an app that is `false` in the TOML. Set it to `true` first, then run the workflow.

---

## 11. Why did an app fail with "no concrete target version" or a version mismatch?

These failures are deliberate safeguards for Tier 0 naming:

- **`no concrete target version`** — the JSON has `"stable": ["any"]`, an empty version, or no version for the selected channel. There is no safe filename to create.
- **`Play version mismatch`** — `apkeep` downloaded the latest Play release instead of the pinned target. When `version_codes` provides a numeric code for the target architecture, `GooglePlayScraper` first tries fetching that `versionCode` via `alltechdev/gplay-apk-downloader`; if the verified `versionName` still does not match (or no fallback succeeds), the artifact is discarded instead of being renamed, and `auto` mode falls back to APKMirror.
- **APKMirror mismatch or missing version** — the fallback could not supply the exact target, so the app is skipped.

To fix it, set a concrete version in the ecosystem JSON or use the `custom_version` input:

```text
some-app=1.2.3
```

Using the correct target version matters because Tier 0 finds cached files by their exact `package_version.ext` name.

---

## 12. How do I fill a large vault without hitting the GitHub Actions time limit?

Use the `limit` input. It is applied **after** already-present vault files are skipped, so repeated bounded runs keep advancing through the remaining apps instead of reprocessing the same first entries.

Example sequence:

1. Run with `limit=25` and `dry_run=true` to confirm the plan.
2. Run with `limit=25` and `dry_run=false`.
3. Repeat the real run; files already in the vault are reported as `already_present`.
4. Increase `limit` when you have enough runtime headroom.

`max_runtime_minutes` lets the job stop gracefully and marks the remaining plans as `skipped`. Use `force=true` only when you intentionally want to replace an existing filename.

The full `all` set is large (hundreds of artifacts), so bounded runs are the recommended way to seed it.

---

## 13. Which HuggingFace secrets and dataset does the source vault use?

| Setting | Purpose |
| :--- | :--- |
| `HF_SOURCE_TOKEN` | Preferred token for source-vault uploads. |
| `HF_TOKEN` | Fallback token when `HF_SOURCE_TOKEN` is not set. |
| `HF_SOURCE_DATASET_ID` | Optional single dataset override in `owner/name` form. |
| `HF_DATASET_ID` | **Patched-output** dataset; do not use it for the source vault. |

When no override is provided, each app uses:

```text
{hf_user or chihafuyu}/{archive_id}
```

With the current ecosystem configs that resolves to `chihafuyu/ZeNiX`. If the dataset does not exist, the workflow creates it as a public dataset. The uploader writes a SHA-256 `vault_manifest.json` alongside the artifacts.

A real run also needs at least one scanner key (`VT_API_KEY`, `HA_API_KEY`, or `MD_API_KEY`). Play credentials are needed for Google Play downloads; without them, `auto` uses APKMirror only and `google_play` alone fails. Dry runs need none of these.

---

## 14. Does the source vault workflow delete or overwrite files?

It never deletes unrelated files. By default it **does** remove older versions of the same package after a replacement upload succeeds, because the workflow is designed to keep one current artifact per app.

Pruning behavior:

- The new artifact is uploaded first. Older files are deleted only after that upload is confirmed.
- Only files recorded in `vault_manifest.json` with the same `package` in the same dataset are candidates. Filename prefixes are not trusted, so `com.foo` cannot delete `com.foo_bar`.
- Versions targeted by the same run are protected, so selecting two known versions does not make them delete each other.
- Files without manifest metadata are left alone.
- A failed upload, a failed delete, or an unreadable remote manifest never removes the old working artifact. The manifest is merged, not replaced with an empty one.
- `prune_old_versions=false` disables remote deletion entirely.

Local files are also cleaned up: verified artifacts are removed after each upload attempt (successful or failed) unless `keep_files=true`. With `no_upload=true`, verified files are removed unless `keep_files=true`; files that fail verification are removed before they can be uploaded.

Pruning happens when a replacement is uploaded. If the target filename is already present, the run reports `already_present` and leaves the vault unchanged; use `force=true` to re-upload and prune, or wait until the target version changes.

---

## 15. Can I keep multiple versions of the same app in the vault?

Yes. Set `prune_old_versions=false` in the workflow, or omit `--prune-old-versions` when running the CLI. The workflow default is `true`.

The version selected by the run is treated as current. If you pin an older version with `custom_version` while a newer file exists in the vault, enabling pruning will delete the newer file as superseded. Disable pruning whenever an ecosystem intentionally pins older versions, or run the vault per ecosystem with a separate dataset.

See §20 below for the full input reference.

---

## 16. Can the builder use upstream CI test builds (Morphe/Piko)?

Yes. Select `patches_track: Test Artifact`. It reads the newest successful `build_pull_request.yml` run on `dev` from the ecosystem's `repo_url`, then downloads its artifact:

- Only runs whose head repository is the ecosystem's `repo_url` itself are eligible, so fork pull-request artifacts are ignored.
- Piko uploads a ZIP named `patches-bundle`; the workflow extracts the `.mpp` member.
- Morphe uploads an `.mpp`-named artifact.
- If the newest runs have no unexpired artifact, the workflow checks older successful runs.
- The payload is checked against GitHub's artifact SHA-256 digest when the artifact exposes one (older artifacts without a digest are accepted with a warning).

GitHub requires authentication for artifact downloads, and the built-in `GITHUB_TOKEN` only has access to this repository. Add `PATCH_SOURCE_TOKEN` as a repository secret: a fine-grained PAT with **Actions: Read** access to the upstream public repository. Without it, the track fails with a clear message.

If you do not want to manage a PAT, use `Pre-release` (or its `Experimental` alias). Piko publishes `v*-dev.*` prereleases with `.mpp` assets, though released builds can lag behind the newest CI build.

> A test build may require newer app versions than the pins in `ecosystem/piko.json`. Non-`Stable` patch tracks (`Pre-release`, `Experimental`, `Custom Local`, `Test Artifact`) check bundle compatibility first and enable `--force` automatically whenever the bundle does not list the pinned target version; if patching still fails, update the ecosystem version or switch back to `Stable`.

See §18 below for the secrets setup.

---

## 17. How do `Experimental`, non-GitHub patch repos, and `Custom Local` work?

- **Non-GitHub patch sources:** Ecosystems such as `hoodles`, `kveld9`, and `kveld9-extra` pass a full `https://host/owner/repo` URL (`https://codeberg.org/...`) instead of `owner/repo`. The engine fetches `.mpp` releases via the Gitea/Forgejo Releases API (`/api/v1/repos/{owner}/{repo}/releases`) rather than `gh`.
- **`Experimental` / `Pre-release` fallback:** Selecting `Experimental` (an alias of `Pre-release`) picks the highest pre-release that includes a `.mpp` asset. If an upstream repo has not published any pre-release yet (e.g. `kveld9-extra`), the pipeline logs a `::warning::` and automatically falls back to the latest `Stable` release (keeping `IS_PRERELEASE=false` when the CLI and app version are also stable).
- **Automatic `--force`:** Non-`Stable` `patches_track` values (`Experimental`, `Pre-release`, `Custom Local`, `Test Artifact`) probe `list-patches` on `Latest Recommended` and pass `--force` only when the bundle does not already declare support for the target version (`Beta`/`Custom` app selections always pass `--force`).
- **`Custom Local`:** Uses a repository-committed bundle from `Custom-Patches/<ecosystem>-custom.mpp` (always lowercase) without querying upstream releases. Only `ginDoki19`, `hoodles`, `hxreborn`, `kveld9`, `kveld9-extra`, `morphe`, and `piko` ship such a file today; other ecosystems fail fast with "Custom patch not found" until you commit your own bundle under that (lowercase) name.

---

## 18. How do I set up my own copy (template, keystore, Telegram, secrets)?

### Create your repository

Click **Use this template** at the top of the repository to create your own copy.

### Generate your custom keystore

To sign your patched APKs you'll need a cryptographic keystore. Helper scripts are included for Linux/macOS/WSL (`generate_keystore.sh`) and Windows PowerShell (`generate_keystore.ps1`).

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

Follow the interactive prompts to set your alias, password, and distinguished name (DNAME). Either script produces a `.keystore` file and a single-line Base64 text file (`custom_keystore_base64.txt`) ready for GitHub Secrets. How the pipeline consumes a custom keystore is covered in §3 above.

### Generate a Telegram session string (optional)

To auto-upload patched APKs to Telegram via a user account (instead of a bot token), you'll need a session string.

1. Ensure **Python 3.12 or newer** is installed (CI runs Python 3.15).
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

### Set up GitHub Secrets

Configure the following secrets at **Settings → Secrets and variables → Actions**:

| Secret | Description |
| :--- | :--- |
| `GH_PAT` | Personal Access Token used by `auto-update-configs.yml` and `convert-to-text-based.yml` to open PRs |
| `GEMINI_API_KEY` | Google Gemini API key for the automated PR code reviewer |
| `KEYSTORE_BASE64` | Contents of `custom_keystore_base64.txt` from keystore generation above (optional; falls back to Morphe's default keystore only when omitted entirely. If set, `KEYSTORE_ALIAS` and `KEYSTORE_PASSWORD` must also be set — partial configuration fails fast instead of silently signing with the default key) |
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
| `SESSION_STRING` | Telegram session string from session generation above for user-account uploads |
| `CHAT_ID` | Target Telegram channel/group ID or private invite link |

> **⚠️ CRITICAL:** You **must** provide at least one of `VT_API_KEY`, `HA_API_KEY`, or `MD_API_KEY`. The pipeline will fail-fast and abort if no malware scanners are configured.

---

## 19. How do I customize ecosystems and patch sources?

Edit the JSON files under `ecosystem/` (e.g., `arandomhooman.json`, `byehi98.json`) to add, remove, or modify tracked applications. How apps are selected for patching is covered in §4 and §8; patch options in §2.

**For Termux local builds:** if your ecosystem uses complex matrices (like `Piko` or `SysAdminDoc`), place split `JSON` files in the `ecosystem` directory and register them in `repo_map.json`. The Termux script parses this map to build its interactive menu.

**Upstream mirror fallback:** the auto-update config workflow reads `repo_map.json`. Add `fallback_urls` to an ecosystem entry to retry a mirror when the primary source is unavailable. Each entry can be a full raw JSON URL or a normal repository URL; repository URLs are expanded automatically for GitHub, GitLab, and Forgejo/Gitea hosts such as `codeberg.org` and `git.kvkdns.org`. Adding another mirror now only needs a `repo_map.json` edit. `kveld9` and `kveld9-extra` use Codeberg as primary with `git.kvkdns.org` as a mirror fallback.

**Non-GitHub patch releases:** `repo_url` accepts either `owner/repo` (GitHub) or a full `https://host/owner/repo` URL. GitHub keeps using its Releases API; other HTTPS hosts are treated as Gitea/Forgejo and read `/api/v1/repos/{owner}/{repo}/releases`. `patches_track: Experimental` (an alias of `Pre-release`) selects releases marked pre-release and falls back to `Stable` with a warning when none exist, while `Stable` selects non-prerelease releases. Non-`Stable` `patches_track` runs enable `--force` automatically when the bundle does not already list the target version. `hoodles`, `kveld9`, and `kveld9-extra` use this to download their `.mpp` bundles directly from Codeberg. See §17 for how these tracks behave at patch time.

**Legitimate upstream downgrades:** the auto-update config workflow never lowers an app's `stable` version, so a degraded or lagging upstream list cannot regress a config — that is what keeps `piko`'s `twitter-newx` pinned at its manually tracked release while upstream's `patches-list.json` still reports an older one. When upstream deliberately rolls a release back (hxreborn dropped the crashing `3way` 3.1.1 in favour of 3.1.0), set `"allow_downgrade": true` on that app entry and the workflow follows it, syncing `version_codes` to the rolled-back build.

**Matrix workflows need manual app entries:** `piko` and `SysAdminDoc` do not use the standard checkbox/text app selection — they build a hardcoded matrix in their workflow files. New apps for those two ecosystems must be added to the matrix by hand; the auto-update workflow's YAML sync only handles standard checkbox and text-input workflows.

**Custom Local availability:** the `Custom Local` patches track reads `Custom-Patches/<ecosystem>-custom.mpp` (always lowercase) from this repository. Only `ginDoki19`, `hoodles`, `hxreborn`, `kveld9`, `kveld9-extra`, `morphe`, and `piko` ship such a file today; for every other ecosystem the track fails fast with "Custom patch not found" until you commit your own bundle under that (lowercase) name.

---

## 20. Source vault: inputs, safety guarantees, and local CLI

Full input reference for the §9 workflow. How apps are selected is covered in §10; version-mismatch safeguards in §11; bounded runs in §12; secrets in §13.

**Run it:**

1. Open **Actions → 📂 Fetch Googlag Apps (Source Vault) → Run workflow**.
2. Set **Ecosystems** to one ecosystem (for example `hxreborn`) or `all`.
3. Leave **App keys** blank to use every `true` app in the selected TOML, or enter an explicit override.
4. Run once with **Dry run** enabled to review the plan and counts.
5. Run again with **Dry run** disabled to download, verify, and upload.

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

**Safety guarantees:**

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

**Source vault vs. patched output:**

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

---

## 21. How do I sync upstream ecosystem artifacts to HuggingFace?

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

---

## 22. How do I patch locally on Termux / Android?

Patch directly on an Android device without depending on GitHub Actions limits. The Termux builder supports dynamic matrix routing via `repo_map.json` (including `fallback_urls`, Gitea/Forgejo releases such as `codeberg.org` and `git.kvkdns.org`, and `Pre-release` → `Stable` fallback), anti-cache corruption, and GitHub API rate-limit bypass.

### Quick Start

Open Termux and run:

```bash
apt update && apt full-upgrade -y && apt install curl -y && \
  bash <(curl -sL https://raw.githubusercontent.com/chihafuyu/Chihafuyu-Builder/main/termux-patch.sh)
```

### Create a Shortcut (Recommended)

Register `chihafuyu` as a one-word command:

```bash
echo 'alias chihafuyu="bash <(curl -sL https://raw.githubusercontent.com/chihafuyu/Chihafuyu-Builder/main/termux-patch.sh)"' >> ~/.bashrc
source ~/.bashrc
```

From then on, just type `chihafuyu` in Termux to start patching.

### Bypass GitHub API Rate Limits (Optional)

Anonymous GitHub API requests are capped at 60 per hour. A classic personal access token (no scopes required) raises this to 5,000 per hour. Generate one at [GitHub Developer Settings](https://github.com/settings/tokens) and store it once:

```bash
echo 'export GITHUB_TOKEN="your_ghp_token_here"' >> ~/.bashrc && source ~/.bashrc
```

---

## 23. How do I run a patcher workflow?

1. Open **Actions** and select the ecosystem patcher workflow (for example, the Morphe or hxreborn patcher).
2. Click **Run workflow**, pick the branch, and fill in the dispatch form.
3. Watch the run; signed APKs are uploaded according to your toggle choices (run artifacts, GitHub Release, HuggingFace, and/or Telegram).

Dispatch inputs:

- **Apps** — `all` or a comma-separated list in text-input ecosystems (§8), or per-app checkboxes in checkbox ecosystems.
- **Architecture** — target ABI (`arm64-v8a` by default).
- **App Version Selection** — `Latest Recommended`, `Beta`, or `Custom` with a `name=version` pair (§1). **Custom Version Code** can pin an exact code (blank = auto).
- **Download Source** — `default` follows the smart fallback chain; forcing a specific source (`google_play`, `huggingface`, `apkmirror`, `apkpure`, `archive`) is useful for troubleshooting (§5).
- **Patches Track** — `Stable`, `Pre-release` (alias `Experimental`), `Custom Local`, or `Test Artifact` (§16, §17).
- **CLI Track** — `Stable` or `Pre-release` Morphe CLI build.
- **Upload toggles** — GitHub Release, HuggingFace, and Telegram outputs are independent; enable only where you want the signed APKs delivered.
- **Continue on error** — debug aid that keeps patching remaining apps after a failure instead of aborting the batch.

> **Note:** at least one malware scanner secret must be configured (§18), or the run fails fast before downloading anything.

---

## 24. How do I use the web UI (GitHub Pages dashboard)?

The static dashboard in `docs/` mirrors the Actions dispatch forms: pick an ecosystem and apps, adjust the standard options, click **Run patching**, then follow job/step progress on the page. When the run finishes, release assets and downloadable artifacts are listed right on the page.

### Enable GitHub Pages (once)

1. Open **Settings → Pages**.
2. Under **Build and deployment**, choose **Deploy from a branch**.
3. Select branch `main` and folder `/docs`, then save.

The dashboard is then served at `https://chihafuyu.github.io/Chihafuyu-Builder/`.

### Create the token the page needs

The page never sees this repository's secrets — those are only readable by workflows on GitHub's runners. Dispatching from the browser needs your own fine-grained token instead:

1. Go to **Settings → Developer settings → Fine-grained tokens → Generate new token**.
2. Set **Resource owner** to your account and **Repository access** to *Only select repositories* → `Chihafuyu-Builder`.
3. Under **Permissions**, grant **Actions: Read and write** (Metadata read-only is granted automatically). Set an expiry you are comfortable with.
4. Paste the token into the dashboard's **GitHub token** field and click **Save & verify**.

The token is stored only in that browser's local storage, is sent only to `api.github.com`, and can be removed any time with the **Clear** button (or revoked on the GitHub token page). Never commit a token into this repository or share it — a token committed to git stays in history even after deletion.

Without a token the page is read-only: you can browse ecosystems, apps, and recent public run status, but dispatching and artifact downloads stay disabled until you connect.

**Theme:** the header **Theme** selector switches between **System** (follows your OS light/dark setting), **Light**, and **Dark**. The choice is stored only in this browser, like the token.

The app list versions follow the selected **Version Selection**: **Beta** shows each app's beta pin (falling back to its stable version, marked `(stable)`, when no beta pin exists), **Custom** shows the version from your `name=version` entry in **Custom Version**, and **Latest Recommended** shows the stable pin.

### After changing ecosystems or workflows

The app catalog comes from the generated `docs/manifest.json`. Regenerate and commit it after ecosystem or patcher-workflow changes:

```bash
python .github/scripts/generate_pages_manifest.py
```

The scheduled auto-update workflow also regenerates the manifest automatically on every run, so routine config updates keep the dashboard current without a manual step.

> **Note:** a full log stream is not available from the GitHub API while a run is in progress, so the page polls job/step status instead; use the run link on the page for the complete live logs on GitHub.

---

## 🙋 Still stuck

Open an issue with:

1. The **workflow run URL** (if GitHub Actions)
2. The **full log output** from the failure
3. The **ecosystem and app** you were patching

The community can usually spot the cause within a few minutes.
