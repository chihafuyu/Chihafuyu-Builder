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

See [README §2](README.md#2-generate-your-custom-keystore) for the helper scripts (`./generate_keystore.sh` on Linux/macOS/WSL and `.\generate_keystore.ps1` on Windows PowerShell) that generate these.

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

To archive the original artifact for the Tier 0 fallback, also set the app to `true` in `config/apps-<ecosystem>.toml` and run the [source vault workflow](README.md#6-fill-the-source-vault-optional).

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

## 8. How do I select apps in large ecosystems like `arandomhooman` and `rushiranpise`?

Because these ecosystems track dozens of apps, the dispatch form uses a **text input** instead of individual checkboxes (to stay under GitHub Actions input limits).

The authoritative app list is `config/apps-{ecosystem}.toml`; this FAQ does not duplicate it.

- Typing `all` in the **Apps to patch** field reads that TOML and processes every app marked `true`.
- To process specific apps without changing the TOML, paste a comma-separated list of keys from that file.

**Example:**

```text
finch, poweramp, webtoon
```

> In the source-vault workflow, a blank **App keys** field is equivalent to `all`. See [Q10](#10-do-i-have-to-list-every-app-in-app-keys-for-the-source-vault).

---

## 9. What is the "Fetch Googlag Apps (Source Vault)" workflow?

It is a **manual-only** workflow that archives original app artifacts into a HuggingFace dataset used as the Tier 0 fallback source. It does **not** patch, sign, generate `options.json`, or publish patched output.

Run it after changing ecosystem configs when you want the vault to contain the new or updated originals. It is intentionally separate from the ecosystem patcher workflows, and it writes to a different dataset from `HF_DATASET_ID`. See [README §6](README.md#6-fill-the-source-vault-optional) for the full input reference.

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

See [README §6](README.md#6-fill-the-source-vault-optional) for the full input reference.

---

## 16. Can the builder use upstream CI test builds (Morphe/Piko)?

Yes. Select `patches_track: Test Artifact`. It reads the newest successful `build_pull_request.yml` run on `dev` from the ecosystem's `repo_url`, then downloads its artifact:

- Piko uploads a ZIP named `patches-bundle`; the workflow extracts the `.mpp` member.
- Morphe uploads an `.mpp`-named artifact.
- If the newest runs have no unexpired artifact, the workflow checks older successful runs.
- The payload is checked against GitHub's artifact SHA-256 digest when the artifact exposes one (older artifacts without a digest are accepted with a warning).

GitHub requires authentication for artifact downloads, and the built-in `GITHUB_TOKEN` only has access to this repository. Add `PATCH_SOURCE_TOKEN` as a repository secret: a fine-grained PAT with **Actions: Read** access to the upstream public repository. Without it, the track fails with a clear message.

If you do not want to manage a PAT, use `Pre-release` (or its `Experimental` alias). Piko publishes `v*-dev.*` prereleases with `.mpp` assets, though released builds can lag behind the newest CI build.

> A test build may require newer app versions than the pins in `ecosystem/piko.json`. Non-`Stable` patch tracks (`Pre-release`, `Experimental`, `Custom Local`, `Test Artifact`) check bundle compatibility first and enable `--force` automatically whenever the bundle does not list the pinned target version; if patching still fails, update the ecosystem version or switch back to `Stable`.

See [README §8](README.md#8-use-upstream-test-builds-optional) for setup details.

---

## 17. How do `Experimental`, non-GitHub patch repos, and `Custom Local` work?

- **Non-GitHub patch sources:** Ecosystems such as `hoodles`, `kveld9`, and `kveld9-extra` pass a full `https://host/owner/repo` URL (`https://codeberg.org/...`) instead of `owner/repo`. The engine fetches `.mpp` releases via the Gitea/Forgejo Releases API (`/api/v1/repos/{owner}/{repo}/releases`) rather than `gh`.
- **`Experimental` / `Pre-release` fallback:** Selecting `Experimental` (an alias of `Pre-release`) picks the highest pre-release that includes a `.mpp` asset. If an upstream repo has not published any pre-release yet (e.g. `kveld9-extra`), the pipeline logs a `::warning::` and automatically falls back to the latest `Stable` release (keeping `IS_PRERELEASE=false` when the CLI and app version are also stable).
- **Automatic `--force`:** Non-`Stable` `patches_track` values (`Experimental`, `Pre-release`, `Custom Local`, `Test Artifact`) probe `list-patches` on `Latest Recommended` and pass `--force` only when the bundle does not already declare support for the target version (`Beta`/`Custom` app selections always pass `--force`).
- **`Custom Local`:** Uses a repository-committed bundle from `Custom-Patches/<ecosystem>-custom.mpp` (always lowercase) without querying upstream releases. Only `ginDoki19`, `hoodles`, `hxreborn`, `kveld9`, `kveld9-extra`, `morphe`, and `piko` ship such a file today; other ecosystems fail fast with "Custom patch not found" until you commit your own bundle under that (lowercase) name.

---

## 🙋 Still stuck

Open an issue with:

1. The **workflow run URL** (if GitHub Actions)
2. The **full log output** from the failure
3. The **ecosystem and app** you were patching

The community can usually spot the cause within a few minutes.
