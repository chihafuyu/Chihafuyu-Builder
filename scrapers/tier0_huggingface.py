"""Tier 0 Scraper: HuggingFace Datasets."""

from __future__ import annotations

from urllib.parse import quote

from core.context import Context, vault_filename
from core.hf_config import resolve_source_dataset_id
from .base import BaseScraper
from ._common import probe_and_download

HF_EXTENSIONS = (".apk", ".xapk", ".apkm", ".apks")


class HuggingfaceScraper(BaseScraper):
    """Scrapes APKs directly from HuggingFace Vaults."""

    @classmethod
    def tier_name(cls) -> str:
        """Returns the tier identifier."""
        return "huggingface"

    @staticmethod
    def _resolve_repo(ctx: Context) -> str | None:
        """Resolves the HuggingFace repo id, validating that inputs exist."""
        return resolve_source_dataset_id(ctx.app_data)

    @staticmethod
    def _build_url(hf_repo: str, filename: str) -> str:
        """Builds an encoded resolve URL safe for spaces and unicode names."""
        repo_path = "/".join(quote(part, safe="") for part in hf_repo.split("/"))
        return (
            f"https://huggingface.co/datasets/{repo_path}"
            f"/resolve/main/{quote(filename, safe='')}"
        )

    def scrape(self, ctx: Context) -> str | None:
        """Executes the scraping process from HuggingFace."""
        hf_repo = self._resolve_repo(ctx)
        if not hf_repo:
            return None

        print(f"[TIER 0] HuggingFace: v{ctx.target_ver}")

        for ext in HF_EXTENSIONS:
            filename = vault_filename(ctx.pkg, ctx.target_ver, ext)
            dl_link = self._build_url(hf_repo, filename)
            out_path = ctx.get_out_path(ext)

            result = probe_and_download(
                ctx, dl_link, out_path, "HuggingFace Vault"
            )
            if result:
                return result

        print(f"[WARN] Not found in '{hf_repo}'.")
        return None
