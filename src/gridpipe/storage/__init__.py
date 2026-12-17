from __future__ import annotations

from gridpipe.config import Settings
from gridpipe.storage.base import (
    RawStore,
    fetched_at_from_key,
    raw_key,
    source_folder_from_key,
)
from gridpipe.storage.local import LocalStore

__all__ = [
    'RawStore',
    'LocalStore',
    'fetched_at_from_key',
    'make_store',
    'raw_key',
    'source_folder_from_key',
]


def make_store(settings: Settings) -> RawStore:
    if settings.store == 'azure':
        from gridpipe.storage.azure_blob import AzureBlobStore

        assert settings.azure_account  # checked by load_settings
        return AzureBlobStore(settings.azure_account, settings.azure_container)
    return LocalStore(settings.data_dir / 'raw')
