"""AzureBlobStore with a fake Azure client: nothing is sent anywhere."""
import pytest

from gridpipe.config import Settings
from gridpipe.storage import make_store
from gridpipe.storage.azure_blob import AzureBlobStore


class FakeBlobClient:
    def __init__(self, blobs, key):
        self.blobs, self.key = blobs, key

    def exists(self):
        return self.key in self.blobs


class FakeDownload:
    def __init__(self, data):
        self.data = data

    def readall(self):
        return self.data


class FakeContainer:
    def __init__(self):
        self.blobs = {}
        self.uploads = []

    def upload_blob(self, key, data, overwrite=False):
        self.uploads.append((key, overwrite))
        self.blobs[key] = data

    def download_blob(self, key):
        return FakeDownload(self.blobs[key])

    def get_blob_client(self, key):
        return FakeBlobClient(self.blobs, key)


class FakeService:
    created = []

    def __init__(self, account_url, credential):
        self.account_url, self.credential = account_url, credential
        self.container = FakeContainer()
        self.container_name = None
        FakeService.created.append(self)

    def get_container_client(self, name):
        self.container_name = name
        return self.container


class FakeCredential:
    pass


@pytest.fixture
def fake_azure(monkeypatch):
    FakeService.created = []
    monkeypatch.setattr('azure.storage.blob.BlobServiceClient', FakeService)
    monkeypatch.setattr('azure.identity.DefaultAzureCredential', FakeCredential)
    return FakeService


def test_the_store_talks_to_the_right_account_and_container(fake_azure):
    AzureBlobStore('acct', 'raw')
    (service,) = fake_azure.created
    assert service.account_url == 'https://acct.blob.core.windows.net'
    assert service.container_name == 'raw'
    assert isinstance(service.credential, FakeCredential)


def test_put_get_and_exists(fake_azure):
    store = AzureBlobStore('acct', 'raw')
    assert store.exists('fuelhh/a.json.gz') is False
    store.put_bytes('fuelhh/a.json.gz', b'bytes')
    assert store.exists('fuelhh/a.json.gz') is True
    assert store.get_bytes('fuelhh/a.json.gz') == b'bytes'
    assert fake_azure.created[0].container.uploads == [('fuelhh/a.json.gz', True)]  # overwrite


def test_make_store_returns_the_azure_store(fake_azure):
    store = make_store(Settings(store='azure', azure_account='acct'))
    assert isinstance(store, AzureBlobStore)
    assert fake_azure.created[0].account_url == 'https://acct.blob.core.windows.net'
