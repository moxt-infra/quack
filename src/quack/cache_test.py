import os
from datetime import timedelta
from unittest import mock

import pytest

from quack.cache import TargetCacheBackendTypeCloud
from quack.config import Config
from quack.exceptions import CacheCorruptionError, CloudStorageError, CloudStorageTransientError


class TestTargetCacheBackendTypeCloud:
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_exists(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        # Mock 云存储客户端
        mock_cloud_client = mock.Mock()
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = True
        backend.load(target)
        mock_local_backend.return_value.load.assert_called_once()
        # 验证 update_access_time 被调用（上传 metadata）
        assert mock_cloud_client.upload.called

    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_exists_ignores_transient_access_time_update_failure(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        mock_cloud_client = mock.Mock()
        mock_cloud_client.upload.side_effect = CloudStorageTransientError(
            "上传文件失败",
            "IncompleteBody",
            code="IncompleteBody",
        )
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = True

        backend.load(target)

        mock_local_backend.return_value.load.assert_called_once()

    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_exists_raises_non_transient_access_time_update_failure(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        mock_cloud_client = mock.Mock()
        mock_cloud_client.upload.side_effect = CloudStorageError("上传文件失败", "AccessDenied", code="AccessDenied")
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = True

        with pytest.raises(CloudStorageError):
            backend.load(target)

    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_not_exists(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        # Mock 云存储客户端
        mock_cloud_client = mock.Mock()
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = False
        backend.load(target)
        # 验证从云存储下载了归档和元数据
        assert mock_cloud_client.download.call_count == 2
        # 验证本地加载被调用
        assert mock_local_backend.return_value.load.call_count == 1

    @mock.patch("quack.cache.shutil.rmtree")
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_corrupt_local_cache_falls_back_to_cloud(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_rmtree: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        mock_cloud_client = mock.Mock()
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = True
        mock_local_backend.return_value.load.side_effect = [CacheCorruptionError("缓存归档解压失败"), None]

        backend.load(target)

        assert mock_cloud_client.download.call_count == 2
        assert mock_rmtree.called

    @mock.patch("quack.cache.shutil.rmtree")
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_corrupt_cloud_cache_raises(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_rmtree: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        mock_cloud_client = mock.Mock()
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        mock_local_backend.return_value.exists.return_value = False
        mock_local_backend.return_value.load.side_effect = CacheCorruptionError("缓存归档解压失败")

        with pytest.raises(CacheCorruptionError):
            backend.load(target)

        assert mock_rmtree.called

    @mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True)
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_save(
        self,
        mock_local_backend: mock.Mock,
        mock_cloud_client_class: mock.Mock,
        mock_test_spec: mock.Mock,
    ):
        # Mock 云存储客户端
        mock_cloud_client = mock.Mock()
        mock_cloud_client_class.shared.return_value = mock_cloud_client

        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        backend.save(target)
        # 验证本地保存被调用
        assert mock_local_backend.return_value.save.call_count == 1
        # 验证上传归档和元数据到云存储
        assert mock_cloud_client.upload.call_count == 2


class TestAccessTimeRefresh:
    @staticmethod
    def backend_after_hit(mock_cloud_client_class, mock_test_spec, modified):
        mock_cloud_client = mock.Mock()
        mock_cloud_client.read_with_modified_time.return_value = ("{}", modified)
        mock_cloud_client_class.shared.return_value = mock_cloud_client
        config = Config.model_construct(cache_access="read_write")
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = "0" * 64
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)
        assert backend.exists(target)
        return backend, target, mock_cloud_client

    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_recently_refreshed_metadata_is_not_uploaded_again(
        self, mock_local_backend, mock_cloud_client_class, mock_test_spec
    ):
        from datetime import UTC, datetime, timedelta

        mock_local_backend.return_value.exists.return_value = True
        backend, target, client = self.backend_after_hit(
            mock_cloud_client_class, mock_test_spec, datetime.now(UTC) - timedelta(hours=2)
        )
        backend.load(target)
        client.upload.assert_not_called()

    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    @pytest.mark.parametrize("age", [timedelta(days=2), None])
    def test_stale_or_unknown_metadata_age_is_refreshed(
        self, mock_local_backend, mock_cloud_client_class, age, mock_test_spec
    ):
        from datetime import UTC, datetime

        mock_local_backend.return_value.exists.return_value = True
        backend, target, client = self.backend_after_hit(
            mock_cloud_client_class, mock_test_spec, None if age is None else datetime.now(UTC) - age
        )
        backend.load(target)
        client.upload.assert_called_once()


class TestMetadataReuse:
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_reuses_the_metadata_read_by_the_hit_check(
        self, mock_local_backend, mock_cloud_client_class, mock_test_spec, tmp_path
    ):
        mock_cloud_client = mock.Mock()
        mock_cloud_client.read_with_modified_time.return_value = ("metadata", None)
        mock_cloud_client_class.shared.return_value = mock_cloud_client
        mock_local_backend.return_value.exists.return_value = False
        mock_local_backend.return_value.get_metadata_path.return_value = str(tmp_path / "meta" / "metadata.json")
        config = Config.model_construct(cache_access="read")
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = "0" * 64
        backend = TargetCacheBackendTypeCloud(config, mock_test_spec.app_name)

        assert backend.exists(target)
        backend.load(target)

        assert (tmp_path / "meta" / "metadata.json").read_text() == "metadata"
        # Only the archive is fetched; the metadata object is not read a second time.
        assert mock_cloud_client.download.call_count == 1
        assert mock_cloud_client.read_with_modified_time.call_count == 1

    @mock.patch("quack.cache.CloudClient")
    def test_missing_metadata_is_a_miss(self, mock_cloud_client_class, mock_test_spec):
        mock_cloud_client = mock.Mock()
        mock_cloud_client.read_with_modified_time.return_value = None
        mock_cloud_client_class.shared.return_value = mock_cloud_client
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = "0" * 64

        assert not TargetCacheBackendTypeCloud(Config.model_construct(), mock_test_spec.app_name).exists(target)


class TestDevBackendHitReuse:
    @mock.patch("quack.cache.CloudClient")
    @mock.patch("quack.cache.TargetCacheBackendTypeLocal")
    def test_load_uses_the_prefix_found_by_the_hit_check(
        self, mock_local_backend, mock_cloud_client_class, mock_test_spec
    ):
        from quack.cache import TargetCacheBackendTypeDev

        mock_cloud_client = mock.Mock()
        mock_cloud_client.read_with_modified_time.return_value = ("{}", None)
        mock_cloud_client_class.shared.return_value = mock_cloud_client
        mock_local_backend.return_value.exists.return_value = True
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = "0" * 64
        backend = TargetCacheBackendTypeDev(Config.model_construct(cache_access="read"), mock_test_spec.app_name)

        assert backend.exists(target)
        backend.load(target)

        # One metadata read for the CI prefix: the hit check's result is reused by load.
        assert mock_cloud_client.read_with_modified_time.call_count == 1
