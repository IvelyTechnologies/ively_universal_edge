from installer.mediamtx_source import find_bundled_archive, resolve_mediamtx_source


def test_reuses_existing_executable(tmp_path):
    mediamtx_dir = tmp_path / "mediamtx"
    mediamtx_dir.mkdir()
    binary = mediamtx_dir / "mediamtx"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)

    source = resolve_mediamtx_source(mediamtx_dir=str(mediamtx_dir), env={})
    assert source.kind == "existing"
    assert source.path == str(binary)
    assert source.ok


def test_prefers_local_binary_env(tmp_path):
    binary = tmp_path / "mediamtx"
    binary.write_text("bin")
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={"IVELY_MEDIAMTX_BIN": str(binary)},
    )
    assert source.kind == "binary"
    assert source.path == str(binary)


def test_missing_local_binary_env_fails(tmp_path):
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={"IVELY_MEDIAMTX_BIN": str(tmp_path / "nope")},
    )
    assert source.kind == "missing"
    assert not source.ok


def test_uses_tgz_env(tmp_path):
    archive = tmp_path / "mediamtx_v1.0.0_linux_amd64.tar.gz"
    archive.write_bytes(b"archive")
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={"IVELY_MEDIAMTX_TGZ": str(archive)},
    )
    assert source.kind == "archive"
    assert source.path == str(archive)


def test_uses_bundled_vendor_archive(tmp_path):
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    older = vendor / "mediamtx_v1.0.0_linux_amd64.tar.gz"
    newer = vendor / "mediamtx_v1.2.0_linux_amd64.tar.gz"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")

    assert find_bundled_archive(vendor) == str(newer)
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={},
        vendor_dir=str(vendor),
    )
    assert source.kind == "archive"
    assert source.path == str(newer)


def test_offline_without_local_source_is_missing(tmp_path):
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={"IVELY_MEDIAMTX_OFFLINE": "1"},
        vendor_dir=str(tmp_path / "vendor"),
    )
    assert source.kind == "missing"
    assert "offline" in source.message.lower()


def test_online_defaults_to_download(tmp_path):
    source = resolve_mediamtx_source(
        mediamtx_dir=str(tmp_path / "missing"),
        env={},
        vendor_dir=str(tmp_path / "vendor"),
    )
    assert source.kind == "download"
    assert source.ok
