"""Tests for structured logging secret redaction and /proc RSS helper."""

from pathlib import Path

from app.logging import REDACTED, redact_sensitive
from scripts.smoke_browser import read_process_tree_rss_mb


def test_redact_sensitive_masks_keys_and_preserves_safe_fields() -> None:
    payload = {
        "company": "Acme Corp",
        "authorization": "Bearer example-value",
        "nested": {
            "api_key": "example-value",
            "database_url": "example-value",
            "count": 3,
        },
    }

    result = redact_sensitive(payload)

    assert result["company"] == "Acme Corp"
    assert result["authorization"] == REDACTED
    assert result["nested"]["api_key"] == REDACTED
    assert result["nested"]["database_url"] == REDACTED
    assert result["nested"]["count"] == 3


def test_redact_sensitive_masks_inline_secret_patterns() -> None:
    # Build synthetic values dynamically so secret scanners never trigger on test fixtures.
    fake_google_key = "AIza" + "0" * 35
    fake_groq_key = "gsk_" + "x" * 32
    fake_dsn = "postgresql+asyncpg://app:" + "dummy-pass" + "@db.example.com/app"
    fake_header = "Header Bearer " + "abc.def.ghi"

    assert redact_sensitive(f"key={fake_google_key}") == f"key={REDACTED}"
    assert redact_sensitive(f"key={fake_groq_key}") == f"key={REDACTED}"
    assert redact_sensitive(fake_dsn) == f"postgresql+asyncpg://app:{REDACTED}@db.example.com/app"
    assert redact_sensitive(fake_header) == f"Header Bearer {REDACTED}"


def test_read_process_tree_rss_mb_sums_descendants(tmp_path: Path) -> None:
    (tmp_path / "100").mkdir()
    (tmp_path / "100" / "status").write_text("PPid:\t1\nVmRSS:\t20480 kB\n", encoding="utf-8")

    (tmp_path / "200").mkdir()
    (tmp_path / "200" / "status").write_text("PPid:\t100\nVmRSS:\t102400 kB\n", encoding="utf-8")

    (tmp_path / "201").mkdir()
    (tmp_path / "201" / "status").write_text("PPid:\t200\nVmRSS:\t51200 kB\n", encoding="utf-8")

    metrics = read_process_tree_rss_mb(root_pid=100, proc_root=tmp_path)

    assert metrics == {
        "python_rss_mb": 20.0,
        "children_rss_mb": 150.0,
        "total_rss_mb": 170.0,
    }


def test_read_process_tree_rss_mb_handles_missing_proc(tmp_path: Path) -> None:
    metrics = read_process_tree_rss_mb(root_pid=100, proc_root=tmp_path / "missing")

    assert metrics == {
        "python_rss_mb": None,
        "children_rss_mb": None,
        "total_rss_mb": None,
    }
