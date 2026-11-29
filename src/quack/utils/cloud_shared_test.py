import threading
from unittest import mock

from quack.config import CacheLimits, CloudConfig
from quack.utils.cloud import CloudClient


def config(prefix: str) -> CloudConfig:
    return CloudConfig(prefix=prefix, endpoint="https://s3.example.com")


def test_one_client_per_configuration_even_when_requested_concurrently():
    CloudClient._shared.clear()
    barrier = threading.Barrier(16)
    clients = []

    def request():
        barrier.wait()
        clients.append(CloudClient.shared(config("s3://bucket/app"), CacheLimits(), 8))

    with mock.patch("quack.utils.cloud.Session") as session:
        threads = [threading.Thread(target=request) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        other = CloudClient.shared(config("s3://other/app"), CacheLimits(), 8)

    assert len({id(client) for client in clients}) == 1
    assert other is not clients[0]
    # Each client comes from its own session; the default session is never shared across threads.
    assert session.call_count == 2
    CloudClient._shared.clear()


def test_connection_pool_has_room_for_every_concurrent_upload():
    from boto3.s3.transfer import TransferConfig

    client = CloudClient(config("s3://bucket/app"), CacheLimits(), concurrency=8)

    assert client._client.meta.config.max_pool_connections == 8 * TransferConfig().max_concurrency
