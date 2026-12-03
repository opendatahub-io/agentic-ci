"""Tests for the safe paths into the agent-writable workdir."""

from agentic_ci.fsutil import rename_sibling, safe_parts, unlink_parts, unlink_under


class TestSafeParts:
    def test_relative_path(self):
        assert safe_parts("_run/route.json") == ("_run", "route.json")

    def test_dot_components_dropped(self):
        assert safe_parts("_run/./route.json") == ("_run", "route.json")

    def test_absolute_rejected(self):
        assert safe_parts("/etc/passwd") is None

    def test_parent_traversal_rejected(self):
        assert safe_parts("_run/../route.json") is None

    def test_empty_rejected(self):
        assert safe_parts("") is None


class TestUnlinkUnder:
    def test_removes_file_under_base(self, tmp_path):
        (tmp_path / "_run").mkdir()
        (tmp_path / "_run" / "route.json").write_text("{}")
        assert unlink_under(tmp_path, "_run/route.json") is None
        assert not (tmp_path / "_run" / "route.json").exists()

    def test_missing_file_is_success(self, tmp_path):
        assert unlink_under(tmp_path, "_run/route.json") is None

    def test_symlinked_directory_is_not_followed(self, tmp_path):
        # A symlink planted at a directory inside the workdir must not
        # redirect the deletion outside the base; the reason names the
        # cause so operators can tell it from a permission error.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "route.json").write_text("keep me")
        base = tmp_path / "work"
        base.mkdir()
        (base / "_run").symlink_to(outside)
        reason = unlink_under(base, "_run/route.json")
        assert reason is not None
        # The exact class depends on the kernel; both name the cause.
        assert "Error" in reason
        assert (outside / "route.json").read_text() == "keep me"

    def test_symlink_at_final_name_is_unlinked_not_followed(self, tmp_path):
        target = tmp_path / "target.json"
        target.write_text("keep me")
        base = tmp_path / "work"
        base.mkdir()
        (base / "route.json").symlink_to(target)
        assert unlink_under(base, "route.json") is None
        assert not (base / "route.json").exists()
        assert target.read_text() == "keep me"

    def test_absolute_and_traversing_rejected_with_reason(self, tmp_path):
        assert unlink_under(tmp_path, "/etc/passwd") == "unsafe relative path"
        assert unlink_under(tmp_path, "../route.json") == "unsafe relative path"

    def test_relative_base_works(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "_run").mkdir()
        (tmp_path / "_run" / "route.json").write_text("{}")
        assert unlink_under(".", "_run/route.json") is None
        assert not (tmp_path / "_run" / "route.json").exists()

    def test_unlink_parts_takes_validated_components(self, tmp_path):
        (tmp_path / "_run").mkdir()
        (tmp_path / "_run" / "route.json").write_text("{}")
        assert unlink_parts(tmp_path, ("_run", "route.json")) is None
        assert not (tmp_path / "_run" / "route.json").exists()

    def test_directory_without_read_permission_is_cleared(self, tmp_path):
        # O_PATH walks a directory the agent locked down to mode 0300, so
        # the file inside is still removed.
        run_dir = tmp_path / "_run"
        run_dir.mkdir()
        (run_dir / "route.json").write_text("{}")
        run_dir.chmod(0o300)
        assert unlink_under(tmp_path, "_run/route.json") is None
        assert not (run_dir / "route.json").exists()

    def test_nul_byte_rejected(self, tmp_path):
        assert unlink_under(tmp_path, "route\x00.json") == "unsafe relative path"

    def test_deeply_nested_path_is_cleared(self, tmp_path):
        # Each parent descriptor closes once its child opens, so depth
        # alone does not exhaust the descriptor limit.
        deep = tmp_path
        parts = []
        for index in range(20):
            deep = deep / f"d{index}"
            parts.append(f"d{index}")
        deep.mkdir(parents=True)
        (deep / "route.json").write_text("{}")
        assert unlink_under(tmp_path, "/".join(parts + ["route.json"])) is None
        assert not (deep / "route.json").exists()

    def test_rename_sibling_renames_without_following_parents(self, tmp_path):
        run_dir = tmp_path / "_run"
        run_dir.mkdir()
        (run_dir / "classifier-output.txt").write_text("stream")
        assert (
            rename_sibling(
                tmp_path, "_run/classifier-output.txt", "classifier-output.txt.attempt-1"
            )
            is None
        )
        assert (run_dir / "classifier-output.txt.attempt-1").read_text() == "stream"
        assert not (run_dir / "classifier-output.txt").exists()

    def test_rename_sibling_refuses_symlinked_parent(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "classifier-output.txt").write_text("stream")
        base = tmp_path / "work"
        base.mkdir()
        (base / "_run").symlink_to(outside)
        reason = rename_sibling(
            base, "_run/classifier-output.txt", "classifier-output.txt.attempt-1"
        )
        assert reason is not None
        assert (outside / "classifier-output.txt").read_text() == "stream"

    def test_rename_sibling_refuses_unsafe_names(self, tmp_path):
        assert rename_sibling(tmp_path, "_run/x", "../escape") is not None
        assert rename_sibling(tmp_path, "_run/x", "a/b") is not None

    def test_unencodable_name_returns_reason(self, tmp_path):
        # A lone surrogate cannot be encoded for the filesystem; the
        # helper must return a reason, not raise.
        reason = unlink_under(tmp_path, "\ud800.json")
        assert reason is not None
        assert "UnicodeEncodeError" in reason
