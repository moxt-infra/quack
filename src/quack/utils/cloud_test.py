from collections.abc import Sequence
from pathlib import Path
from unittest import mock

import pytest
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from quack.exceptions import CloudStorageError, CloudStorageTransientError
from quack.utils.cloud import UPLOAD_ATTEMPTS, CloudClient


@pytest.fixture(autouse=True)
def no_retry_delay():
    with mock.patch("quack.utils.cloud.time.sleep") as sleep:
        yield sleep


def _cloud_client_with_upload_error(error: Exception | Sequence[Exception | None]) -> CloudClient:
    client = CloudClient.__new__(CloudClient)
    client._base_path = ""
    client._bucket_name = "bucket"
    client._client = mock.Mock()
    client._client.upload_file.side_effect = error
    return client


def _s3_upload_error_from_client_error(code: str, operation: str = "PutObject") -> S3UploadFailedError:
    client_error = ClientError(
        {"Error": {"Code": code, "Message": code}},
        operation,
    )
    try:
        raise S3UploadFailedError("Failed to upload cache.tar.zst") from client_error
    except S3UploadFailedError as e:
        return e


def _s3_upload_error_from_message(code: str) -> S3UploadFailedError:
    return S3UploadFailedError(
        f"Failed to upload cache.tar.zst: An error occurred ({code}) when calling the PutObject operation: {code}"
    )


def test_upload_wraps_incomplete_body_as_transient_error(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")

    client = _cloud_client_with_upload_error(_s3_upload_error_from_client_error("IncompleteBody"))

    with pytest.raises(CloudStorageTransientError) as exc_info:
        client.upload(str(local_file), "dest/cache.tar.zst")

    assert exc_info.value.code == "IncompleteBody"


def test_upload_extracts_error_code_from_s3_transfer_message(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")

    client = _cloud_client_with_upload_error(_s3_upload_error_from_message("IncompleteBody"))

    with pytest.raises(CloudStorageTransientError) as exc_info:
        client.upload(str(local_file), "dest/cache.tar.zst")

    assert exc_info.value.code == "IncompleteBody"


def test_upload_keeps_access_denied_as_non_transient_error(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")

    client = _cloud_client_with_upload_error(_s3_upload_error_from_client_error("AccessDenied"))

    with pytest.raises(CloudStorageError) as exc_info:
        client.upload(str(local_file), "dest/cache.tar.zst")

    assert not isinstance(exc_info.value, CloudStorageTransientError)
    assert exc_info.value.code == "AccessDenied"
    assert client._client.upload_file.call_count == 1


def test_upload_restarts_after_multipart_part_is_lost(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")
    lost_part = _s3_upload_error_from_client_error("InvalidPart", "CompleteMultipartUpload")

    client = _cloud_client_with_upload_error([lost_part, None])

    client.upload(str(local_file), "dest/cache.tar.zst")

    assert client._client.upload_file.call_count == 2


def test_upload_restarts_after_read_timeout(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")
    timeout = ReadTimeoutError(endpoint_url="https://bucket.r2.example/cache.tar.zst")

    client = _cloud_client_with_upload_error([timeout, timeout, None])

    client.upload(str(local_file), "dest/cache.tar.zst")

    assert client._client.upload_file.call_count == 3


def test_upload_reports_transient_error_after_all_attempts_fail(tmp_path: Path):
    local_file = tmp_path / "cache.tar.zst"
    local_file.write_bytes(b"cache")
    lost_part = _s3_upload_error_from_client_error("InvalidPart", "CompleteMultipartUpload")

    client = _cloud_client_with_upload_error([lost_part] * UPLOAD_ATTEMPTS)

    with pytest.raises(CloudStorageTransientError) as exc_info:
        client.upload(str(local_file), "dest/cache.tar.zst")

    assert exc_info.value.code == "InvalidPart"
    assert client._client.upload_file.call_count == UPLOAD_ATTEMPTS


def test_exists_wraps_endpoint_connection_error_as_transient_error():
    client = CloudClient.__new__(CloudClient)
    client._base_path = ""
    client._bucket_name = "bucket"
    client._client = mock.Mock()
    client._client.head_object.side_effect = EndpointConnectionError(endpoint_url="https://s3.example")

    with pytest.raises(CloudStorageTransientError) as exc_info:
        client.exists("cache-metadata.json")

    assert exc_info.value.code is None
