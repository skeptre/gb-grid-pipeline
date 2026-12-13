from __future__ import annotations


class AzureBlobStore:
    """Raw store backed by an Azure Blob Storage container.

    DefaultAzureCredential tries several sign-in methods in order and uses the
    first that works: `az login` on a laptop, the OIDC sign-in from
    azure/login in GitHub Actions. No storage key exists: the account has
    shared-key access switched off.
    """

    def __init__(self, account: str, container: str):
        # Imported here so local runs and tests do not need Azure at all.
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        service = BlobServiceClient(
            account_url=f'https://{account}.blob.core.windows.net',
            credential=DefaultAzureCredential(),
        )
        self.container = service.get_container_client(container)

    def put_bytes(self, key: str, data: bytes) -> None:
        self.container.upload_blob(key, data, overwrite=True)

    def get_bytes(self, key: str) -> bytes:
        return self.container.download_blob(key).readall()

    def exists(self, key: str) -> bool:
        return self.container.get_blob_client(key).exists()
