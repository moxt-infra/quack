"""@no-uc: Technical regression; the real CLI must preserve cache trust and filesystem boundaries."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import zstandard

from quack.exceptions import CacheSecurityError
from quack.utils.archiver import Archiver

SOURCE = os.environ.get("QUACK_TEST_SOURCE", str(Path(__file__).resolve().parents[1]))
SHA = "a" * 40
CHECKSUM = "b" * 64
ROOT = ".quack-cache-v2/demo"


def archive(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return zstandard.ZstdCompressor().compress(stream.getvalue())


class Store:
    def __init__(self, *, writable: bool):
        self.objects: dict[str, bytes] = {}
        self.writable = writable
        self.requests: list[tuple[str, str, str | None]] = []
        self.list_requests = 0
        self.archive_status = 200

    def seed(self, data: bytes, *, digest: str | None = None, checksum: str = CHECKSUM):
        file_checksum = digest or hashlib.sha256(data).hexdigest()
        metadata = json.dumps(
            {
                "format_version": 2,
                "target_name": "demo:build",
                "target_checksum": checksum,
                "file_checksum": file_checksum,
                "commit_sha": SHA,
            }
        ).encode()
        key = f"{ROOT}/demo:build/{checksum[:2]}/{checksum[2:]}"
        # Format v2 commit indexes read the target-named archive; normal cache reads the object named by its digest.
        self.objects[f"{key}/demo:build.tar.zst"] = data
        self.objects[f"{key}/{file_checksum}.tar.zst"] = data
        self.objects[f"{key}/_metadata.json"] = metadata
        self.objects[f"{ROOT}/_commits/{SHA}/demo:build.json"] = metadata
        # The same fixture can reproduce the pre-v2 implementation's failures.
        for name, value in list(self.objects.items()):
            self.objects[name.replace(".quack-cache-v2/", ".quack-cache/")] = value


@contextmanager
def s3_server(*, writable: bool = False):
    store = Store(writable=writable)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object):
            pass

        def do_HEAD(self):
            self.respond(False)

        def do_GET(self):
            self.respond(True)

        def do_PUT(self):
            key = unquote(urlsplit(self.path).path.removeprefix("/bucket/"))
            store.requests.append(("PUT", key, self.headers.get("X-Amz-Security-Token")))
            if store.writable:
                store.objects[key] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.send_header("ETag", '"fixture"')
                self.end_headers()
            else:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"<Error><Code>AccessDenied</Code></Error>")

        def respond(self, body: bool):
            parsed = urlsplit(self.path)
            key = unquote(parsed.path.removeprefix("/bucket/"))
            store.requests.append((self.command, key, self.headers.get("X-Amz-Security-Token")))
            if parsed.query:
                store.list_requests += 1
                prefix = parse_qs(parsed.query).get("prefix", [""])[0]
                keys = [key for key in store.objects if key.startswith(prefix)]
                data = (
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    "<IsTruncated>false</IsTruncated>"
                    + "".join(
                        f"<Contents><Key>{key}</Key><Size>{len(store.objects[key])}</Size></Contents>" for key in keys
                    )
                    + "</ListBucketResult>"
                ).encode()
                status = 200
            else:
                data = store.objects.get(key, b"<Error><Code>NoSuchKey</Code></Error>")
                status = 200 if key in store.objects else 404
                if self.command == "GET" and key.endswith(".tar.zst") and store.archive_status != 200:
                    status = store.archive_status
                    code = {403: "AccessDenied", 503: "ServiceUnavailable"}.get(status)
                    # A status without a code stands for a response that carries no S3 error document.
                    data = f"<Error><Code>{code}</Code></Error>".encode() if code else b""
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", '"fixture"')
            self.end_headers()
            if body:
                self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield store, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def run_cli(
    root: Path, *args: str, endpoint: str = "", settings: dict[str, str] | None = None, dependencies: str = "[]"
):
    root.mkdir(exist_ok=True)
    (root / "quack.yaml").write_text(f"""app_name: demo
targets:
  - name: demo:build
    description: Build a fixture
    dependencies: {dependencies}
    outputs:
      paths: [dist]
    operations:
      build:
        command: mkdir -p dist && printf '%s' "${{FIXTURE_OUTPUT:-built}}" > dist/result.txt && printf ran >> builds.txt
""")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "PYTHONPATH": SOURCE,
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "CI": "true",
        "GITHUB_SHA": SHA,
        "QUACK_CACHE": "cloud",
        "QUACK_CLOUD__PREFIX": "s3://bucket",
        "QUACK_CLOUD__REGION": "auto",
        "QUACK_CLOUD__ENDPOINT": endpoint,
        "QUACK_CLOUD__ACCESS_KEY_ID": "fixture-id",
        "QUACK_CLOUD__ACCESS_KEY_SECRET": "fixture-secret",
        "QUACK_SAVE_FOR_LOAD": "true",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_ENDPOINT_URL_S3": endpoint or "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    env.update(settings or {})
    return subprocess.run(
        [sys.executable, "-m", "quack", *args], cwd=root, env=env, capture_output=True, text=True, timeout=20
    )


def test_security_read_miss_builds_without_cloud_writes(tmp_path):
    with s3_server() as (store, endpoint):
        result = run_cli(tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "built"
    assert not any(method == "PUT" for method, _, _ in store.requests)


def test_security_read_load_only_uses_exact_objects_and_never_writes(tmp_path):
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"cached"}))
        key = f"{ROOT}/demo:build/{CHECKSUM[:2]}/{CHECKSUM[2:]}/demo:build.tar.zst"
        store.objects[f"{key}.extra/../../../outside.txt"] = b"poison"
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "cached"
    assert not (tmp_path / "builds.txt").exists()
    assert not any(method == "PUT" for method, _, _ in store.requests)
    assert store.list_requests == 0


def test_security_none_never_contacts_cloud(tmp_path):
    with s3_server() as (store, endpoint):
        result = run_cli(tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "none"})
    assert result.returncode == 0, result.stderr
    assert store.requests == []


def test_security_none_rejects_load_only_before_any_cloud_request(tmp_path):
    with s3_server() as (store, endpoint):
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "none"}
        )
    assert result.returncode != 0
    assert store.requests == []
    assert not (tmp_path / "builds.txt").exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"dist/result.txt": b"cached", "scripts/deploy.sh": b"poison"},
        {"dist/result.txt": b"cached", "../outside.txt": b"poison"},
    ],
)
def test_security_rejects_archive_outside_declared_outputs_before_install(tmp_path, payload):
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist/result.txt").write_text("original")
    with s3_server() as (store, endpoint):
        store.seed(archive(payload))
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert (tmp_path / "dist/result.txt").read_text() == "original"
    assert not (tmp_path / "scripts/deploy.sh").exists()
    assert not (tmp_path / "builds.txt").exists()


def test_security_rejects_existing_destination_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "result.txt").write_text("original")
    (tmp_path / "dist").symlink_to(outside, target_is_directory=True)
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"poison"}))
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert (outside / "result.txt").read_text() == "original"


def test_security_rejects_modified_archive_digest(tmp_path):
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"poison"}), digest="0" * 64)
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert not (tmp_path / "dist/result.txt").exists()


def test_security_rejects_invalid_index_without_following_its_checksum(tmp_path):
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"poison"}), checksum="../escape")
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert len(store.requests) == 1


def test_security_session_token_reaches_s3_requests(tmp_path):
    with s3_server() as (store, endpoint):
        result = run_cli(
            tmp_path,
            "demo:build",
            endpoint=endpoint,
            settings={"QUACK_CACHE_ACCESS": "read", "QUACK_CLOUD__SESSION_TOKEN": "fixture-session"},
        )
    assert result.returncode == 0, result.stderr
    assert store.requests and all(token == "fixture-session" for _, _, token in store.requests)


def test_security_storage_change_does_not_reuse_local_cache(tmp_path):
    settings = {"QUACK_CACHE": "local", "QUACK_SAVE_FOR_LOAD": "false"}
    first = run_cli(tmp_path, "demo:build", settings={**settings, "QUACK_CLOUD__PREFIX": "s3://first"})
    assert first.returncode == 0, first.stderr
    (tmp_path / "dist/result.txt").write_text("changed")
    second = run_cli(tmp_path, "demo:build", settings={**settings, "QUACK_CLOUD__PREFIX": "s3://second"})
    assert second.returncode == 0, second.stderr
    assert (tmp_path / "builds.txt").read_text() == "ranran"


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_ARCHIVE_BYTES", "MAX_EXPANDED_BYTES", "MAX_ENTRIES"])
def test_security_limits_reject_archive_before_install(tmp_path, limit):
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"x" * 1024, "dist/other.txt": b"other"}))
        result = run_cli(
            tmp_path,
            "--load-only",
            "demo:build",
            endpoint=endpoint,
            settings={
                "QUACK_CACHE_ACCESS": "read",
                f"QUACK_CACHE_LIMITS__{limit}": "1" if limit == "MAX_ENTRIES" else "32",
            },
        )
    assert result.returncode != 0
    assert not (tmp_path / "dist/result.txt").exists()


@pytest.mark.parametrize("cache", ["local", "false"])
def test_security_local_or_disabled_cache_never_publishes_a_commit_index(tmp_path, cache):
    with s3_server() as (store, endpoint):
        result = run_cli(tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CACHE": cache})
    assert result.returncode == 0, result.stderr
    assert store.requests == []


def test_security_writer_and_cold_read_only_consumer_share_verified_commit_artifact(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        writer = run_cli(tmp_path, "demo:build", endpoint=endpoint)
        assert writer.returncode == 0, writer.stderr
        index_key = f"{ROOT}/_commits/{SHA}/demo:build.json"
        index = json.loads(store.objects[index_key])
        assert index["format_version"] == 3
        puts = [key for method, key, _ in store.requests if method == "PUT"]
        assert puts[-2:] == [f"{ROOT}/_commit-archives/{index['file_checksum']}.tar.zst", index_key]
        shutil.rmtree(tmp_path / "cache")
        (tmp_path / "dist/result.txt").unlink()
        store.requests.clear()
        reader = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
        assert reader.returncode == 0, reader.stderr
        assert not any(method == "PUT" for method, _, _ in store.requests)
    assert (tmp_path / "dist/result.txt").read_text() == "built"
    assert (tmp_path / "builds.txt").read_text() == "ran"


def test_security_same_target_checksum_keeps_both_commit_archives(tmp_path):
    other_sha = "b" * 40
    with s3_server(writable=True) as (store, endpoint):
        first = run_cli(tmp_path / "first", "demo:build", endpoint=endpoint)
        assert first.returncode == 0, first.stderr
        first_index = json.loads(store.objects[f"{ROOT}/_commits/{SHA}/demo:build.json"])
        # Model two producers that both missed the normal cache before either published it.
        metadata_key = next(key for key in store.objects if key.endswith("/_metadata.json"))
        del store.objects[metadata_key]
        second = run_cli(
            tmp_path / "second",
            "demo:build",
            endpoint=endpoint,
            settings={"GITHUB_SHA": other_sha, "FIXTURE_OUTPUT": "different"},
        )
        assert second.returncode == 0, second.stderr
        second_index = json.loads(store.objects[f"{ROOT}/_commits/{other_sha}/demo:build.json"])
        assert first_index["target_checksum"] == second_index["target_checksum"]
        assert first_index["file_checksum"] != second_index["file_checksum"]

        for commit, expected in ((SHA, "built"), (other_sha, "different")):
            reader = tmp_path / commit
            result = run_cli(
                reader,
                "--load-only",
                "demo:build",
                endpoint=endpoint,
                settings={"GITHUB_SHA": commit, "QUACK_CACHE_ACCESS": "read"},
            )
            assert result.returncode == 0, result.stderr
            assert (reader / "dist/result.txt").read_text() == expected


def publish_competing_normal_cache_entries(tmp_path: Path, store: Store, endpoint: str) -> tuple[str, bytes]:
    """Model two producers that both missed the normal cache and published different archive bytes."""
    first = run_cli(tmp_path / "first", "demo:build", endpoint=endpoint)
    assert first.returncode == 0, first.stderr
    metadata_key = next(key for key in store.objects if key.endswith("/_metadata.json"))
    first_metadata = store.objects.pop(metadata_key)
    second = run_cli(tmp_path / "second", "demo:build", endpoint=endpoint, settings={"FIXTURE_OUTPUT": "different"})
    assert second.returncode == 0, second.stderr
    assert store.objects[metadata_key] != first_metadata
    return metadata_key, first_metadata


def test_security_access_time_refresh_keeps_shared_cache_entry_restorable(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        publish_competing_normal_cache_entries(tmp_path, store, endpoint)
        # The first producer reuses its local archive; refreshing the shared entry must not describe other bytes.
        refresh = run_cli(tmp_path / "first", "demo:build", endpoint=endpoint)
        assert refresh.returncode == 0, refresh.stderr
        reader = run_cli(tmp_path / "reader", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert reader.returncode == 0, reader.stderr
    assert not (tmp_path / "reader/builds.txt").exists()
    assert (tmp_path / "reader/dist/result.txt").read_text() in ("built", "different")


def test_security_interleaved_producers_keep_shared_cache_entry_restorable(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        metadata_key, first_metadata = publish_competing_normal_cache_entries(tmp_path, store, endpoint)
        # The first producer's archive upload finished before the second one, but its metadata finished last.
        store.objects[metadata_key] = first_metadata
        reader = run_cli(tmp_path / "reader", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert reader.returncode == 0, reader.stderr
    assert not (tmp_path / "reader/builds.txt").exists()
    assert (tmp_path / "reader/dist/result.txt").read_text() == "built"


def test_security_local_hit_does_not_publish_metadata_for_missing_remote_archive(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        metadata_key, first_metadata = publish_competing_normal_cache_entries(tmp_path, store, endpoint)
        second_metadata = store.objects[metadata_key]
        # The first producer's archive is gone remotely, while its local copy still satisfies the hit.
        first_digest = json.loads(first_metadata)["file_checksum"]
        del store.objects[f"{metadata_key.removesuffix('_metadata.json')}{first_digest}.tar.zst"]
        (tmp_path / "first/dist/result.txt").unlink()
        store.requests.clear()
        refresh = run_cli(
            tmp_path / "first", "demo:build", endpoint=endpoint, settings={"QUACK_SAVE_FOR_LOAD": "false"}
        )
        assert refresh.returncode == 0, refresh.stderr
        assert (tmp_path / "first/dist/result.txt").read_text() == "built"
        assert (tmp_path / "first/builds.txt").read_text() == "ran"
        assert not any(method == "PUT" for method, _, _ in store.requests)
        assert store.objects[metadata_key] == second_metadata
        reader = run_cli(tmp_path / "reader", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert reader.returncode == 0, reader.stderr
    assert not (tmp_path / "reader/builds.txt").exists()
    assert (tmp_path / "reader/dist/result.txt").read_text() == "different"


def test_security_mismatched_target_named_cache_entry_is_rebuilt_and_republished(tmp_path):
    checksum = hashlib.sha256(repr([]).encode()).hexdigest()
    digest = "0" * 64
    with s3_server(writable=True) as (store, endpoint):
        # An entry from the target-named layout whose metadata describes another producer's archive.
        store.seed(archive({"dist/result.txt": b"cached"}), digest=digest, checksum=checksum)
        del store.objects[f"{ROOT}/demo:build/{checksum[:2]}/{checksum[2:]}/{digest}.tar.zst"]
        writer = run_cli(tmp_path / "writer", "demo:build", endpoint=endpoint)
        assert writer.returncode == 0, writer.stderr
        assert (tmp_path / "writer/builds.txt").read_text() == "ran"
        reader = run_cli(tmp_path / "reader", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert reader.returncode == 0, reader.stderr
    assert not (tmp_path / "reader/builds.txt").exists()
    assert (tmp_path / "reader/dist/result.txt").read_text() == "built"


def test_security_pax_size_override_cannot_hide_an_oversized_header(tmp_path, monkeypatch):
    entry = tarfile.TarInfo("dist/result.txt")
    entry.pax_headers = {"size": "512"}
    oversized = tarfile.TarInfo("pax")
    oversized.type = tarfile.XHDTYPE
    oversized.size = 1024**2 + 512
    # The raw size is zero. The old preflight stopped at the zero-filled data block.
    raw_tar = entry.tobuf(tarfile.PAX_FORMAT) + bytes(512) + oversized.tobuf(tarfile.USTAR_FORMAT)
    data = zstandard.ZstdCompressor().compress(raw_tar)
    path = tmp_path / "malicious.tar.zst"
    path.write_bytes(data)

    def fail_if_parsed(*_args, **_kwargs):
        pytest.fail("Unsafe archive reached the tar parser")

    monkeypatch.setattr(tarfile, "open", fail_if_parsed)
    with pytest.raises(CacheSecurityError, match="extension exceeds"):
        Archiver.extract(str(path), str(tmp_path), outputs=["dist"], expected_checksum=hashlib.sha256(data).hexdigest())


def test_security_pax_size_override_restores_valid_members(tmp_path):
    entry = tarfile.TarInfo(f"dist/{'a' * 120}.txt")
    entry.pax_headers = {"size": "512"}
    payload = b"a" * 512
    raw_tar = entry.tobuf(tarfile.PAX_FORMAT) + payload + bytes(1024)
    data = zstandard.ZstdCompressor().compress(raw_tar)
    path = tmp_path / "valid.tar.zst"
    path.write_bytes(data)
    Archiver.extract(str(path), str(tmp_path), outputs=["dist"], expected_checksum=hashlib.sha256(data).hexdigest())
    assert (tmp_path / entry.name).read_bytes() == payload


def test_security_r2_rejects_missing_endpoint_without_network_access(tmp_path):
    result = run_cli(tmp_path, "demo:build", settings={"QUACK_CLOUD__PROVIDER": "r2"})
    assert result.returncode != 0
    assert "explicit HTTPS R2 endpoint" in result.stderr
    assert "fixture-secret" not in result.stderr
    assert not (tmp_path / "builds.txt").exists()


def test_security_regular_output_replacement_does_not_modify_a_hard_link(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("original")
    (tmp_path / "dist").mkdir()
    os.link(outside, tmp_path / "dist/result.txt")
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"cached"}))
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "cached"
    assert outside.read_text() == "original"


def test_security_rejects_archive_link_before_installing_valid_files(tmp_path):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        entry = tarfile.TarInfo("dist/result.txt")
        entry.size = 6
        tar.addfile(entry, io.BytesIO(b"cached"))
        link = tarfile.TarInfo("dist/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside.txt"
        tar.addfile(link)
    with s3_server() as (store, endpoint):
        store.seed(zstandard.ZstdCompressor().compress(stream.getvalue()))
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert not (tmp_path / "dist/result.txt").exists()


def test_security_rejects_oversized_zstd_window_before_install(tmp_path):
    raw_tar = zstandard.ZstdDecompressor().decompress(archive({"dist/result.txt": b"cached"}))
    stream = io.BytesIO()
    with zstandard.ZstdCompressor().stream_writer(stream, closefd=False) as writer:
        writer.write(raw_tar)
    data = bytearray(stream.getvalue())
    data[5] = 0x90  # A streaming frame with a 256 MiB window descriptor.
    assert zstandard.get_frame_parameters(data).window_size == 256 * 1024**2
    with s3_server() as (store, endpoint):
        store.seed(bytes(data))
        result = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
    assert result.returncode != 0
    assert not (tmp_path / "dist/result.txt").exists()


def test_security_explicit_config_file_ignores_stale_workspace_config(tmp_path):
    private_config = tmp_path.parent / f"{tmp_path.name}-private.yaml"
    private_config.write_text("cache_access: read\n")
    (tmp_path / ".quack.yaml").write_text("cache_access: none\n")
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"cached"}))
        result = run_cli(
            tmp_path,
            "--load-only",
            "demo:build",
            endpoint=endpoint,
            settings={"QUACK_CONFIG_FILE": str(private_config)},
        )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "cached"
    assert not any(method == "PUT" for method, _, _ in store.requests)


def test_security_missing_explicit_config_file_does_not_fall_back(tmp_path):
    with s3_server() as (store, endpoint):
        result = run_cli(
            tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CONFIG_FILE": str(tmp_path / "missing.yaml")}
        )
    assert result.returncode != 0
    assert store.requests == []
    assert not (tmp_path / "builds.txt").exists()


def test_security_restore_preserves_identical_file_timestamp_and_replaces_modified_content(tmp_path):
    with s3_server() as (store, endpoint):
        store.seed(archive({"dist/result.txt": b"cached"}))
        settings = {"QUACK_CACHE_ACCESS": "read"}
        first = run_cli(tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings=settings)
        assert first.returncode == 0, first.stderr
        output = tmp_path / "dist/result.txt"
        historical_time = 1_600_000_000_000_000_000
        os.utime(output, ns=(historical_time, historical_time))
        same = run_cli(tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings=settings)
        assert same.returncode == 0, same.stderr
        assert output.stat().st_mtime_ns == historical_time
        output.write_text("modified")
        os.utime(output, ns=(historical_time, historical_time))
        replaced = run_cli(tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings=settings)
        assert replaced.returncode == 0, replaced.stderr
        assert output.read_text() == "cached"
        assert output.stat().st_mtime_ns > historical_time


@pytest.mark.parametrize("status", [403, 409, 503])
def test_security_remote_archive_error_respects_normal_fallback_boundary(tmp_path, status):
    with s3_server() as (store, endpoint):
        checksum = hashlib.sha256(repr([]).encode()).hexdigest()
        store.seed(archive({"dist/result.txt": b"cached"}), checksum=checksum)
        store.archive_status = status
        result = run_cli(tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    if status == 403:
        assert result.returncode != 0
        assert not (tmp_path / "builds.txt").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "dist/result.txt").read_text() == "built"
    assert not any(method == "PUT" for method, _, _ in store.requests)


def test_cache_only_miss_exits_3_without_building_or_writing(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        result = run_cli(tmp_path, "--cache-only", "demo:build", endpoint=endpoint)
    assert result.returncode == 3, result.stderr
    assert not (tmp_path / "builds.txt").exists()
    assert not (tmp_path / "dist").exists()
    assert not any(method == "PUT" for method, _, _ in store.requests)


def test_cache_only_hit_publishes_the_commit_index_a_cold_reader_restores(tmp_path):
    with s3_server(writable=True) as (store, endpoint):
        checksum = hashlib.sha256(repr([]).encode()).hexdigest()
        store.seed(archive({"dist/result.txt": b"cached"}), checksum=checksum)
        index_key = f"{ROOT}/_commits/{SHA}/demo:build.json"
        # Only this run may produce the commit index, as on a commit whose target checksum an earlier commit built.
        del store.objects[index_key]
        result = run_cli(tmp_path, "--cache-only", "demo:build", endpoint=endpoint)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "builds.txt").exists()
        assert json.loads(store.objects[index_key])["format_version"] == 3

        shutil.rmtree(tmp_path / "cache")
        shutil.rmtree(tmp_path / "dist")
        reader = run_cli(
            tmp_path, "--load-only", "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"}
        )
        assert reader.returncode == 0, reader.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "cached"


@pytest.mark.parametrize("flags", [("--cache-only", "--load-only"), ("--cache-only", "--deps-only")])
def test_cache_only_rejects_other_execution_modes(tmp_path, flags):
    result = run_cli(tmp_path, *flags, "demo:build")
    assert result.returncode == 1
    assert not (tmp_path / "builds.txt").exists()


def test_security_corrupt_zstd_archive_can_rebuild_without_load_only(tmp_path):
    with s3_server() as (store, endpoint):
        checksum = hashlib.sha256(repr([]).encode()).hexdigest()
        store.seed(b"invalid-zstd-frame", checksum=checksum)
        result = run_cli(tmp_path, "demo:build", endpoint=endpoint, settings={"QUACK_CACHE_ACCESS": "read"})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "dist/result.txt").read_text() == "built"
    assert not any(method == "PUT" for method, _, _ in store.requests)


@pytest.mark.parametrize("name", ["guide.md", "模型与 定价.md", 'quote"tab\t\r.md'])
def test_source_dependency_rebuilds_when_any_matching_git_path_changes(tmp_path, name):
    def build(*, ci: bool) -> int:
        result = run_cli(
            tmp_path,
            "demo:build",
            settings={"QUACK_CACHE": "local", "QUACK_SAVE_FOR_LOAD": "false", "CI": "true" if ci else ""},
            dependencies=r"[{type: source, paths: ['^docs/.*\.md$']}]",
        )
        assert result.returncode == 0, result.stderr
        return (tmp_path / "builds.txt").read_text().count("ran")

    docs = tmp_path / "docs"
    docs.mkdir()
    # The pattern always matches this file, so an unmatched sibling cannot surface as a configuration error.
    (docs / "README.md").write_text("index")
    article = docs / name
    article.write_text("before")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "docs"], check=True)

    assert build(ci=True) == 1
    assert build(ci=True) == 1
    article.write_text("after")
    assert build(ci=True) == 2

    # Outside CI, untracked files count and tracked files deleted from the working tree are skipped.
    (docs / f"new-{name}").write_text("draft")
    assert build(ci=False) == 3
    article.unlink()
    assert build(ci=False) == 4
