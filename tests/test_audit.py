from iphone_agent import audit


def test_append_rotates_once_the_journal_passes_the_size_limit(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = audit.AuditLog(path)
    try:
        first = log.append("request", action="tap", request_id="a")
        monkeypatch.setattr(audit, "ROTATE_BYTES", path.stat().st_size - 1)
        second = log.append("request", action="swipe", request_id="b")
        assert log.set_aside is not None and log.set_aside.name.startswith("audit-full-")
        assert second["previous"] == "0" * 64
        assert [r["hash"] for r in audit.AuditLog.verify(log.set_aside)] == [first["hash"]]
        assert [r["action"] for r in audit.AuditLog.verify(path)] == ["swipe"]
        # The writer lock moved to the new journal.
        try:
            audit.AuditLog(path)
        except audit.AuditLogBusy:
            pass
        else:
            raise AssertionError("rotated journal must stay locked by its writer")
    finally:
        log.close()


def test_sensitive_fields_are_hashed_and_diagnostics_are_kept(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = audit.AuditLog(path)
    try:
        log.append("result", request_id="a", action="type_text", status="error", error_type="ValueError",
                   text="hunter2", params={"text": "hunter2"},
                   error_summary="   field   not\nfocused " + "x" * 500)
    finally:
        log.close()
    raw = path.read_text()
    assert "hunter2" not in raw
    (record,) = audit.AuditLog.verify(path)
    assert record["text_sha256"] == audit.digest("hunter2")
    assert record["params_sha256"] == audit.digest({"text": "hunter2"})
    assert record["action"] == "type_text" and record["error_type"] == "ValueError"
    assert record["error_summary"].startswith("field not focused x")
    assert len(record["error_summary"]) == audit.ERROR_SUMMARY_CHARS


def test_summary_reports_a_missing_journal_and_unresolved_requests(tmp_path):
    path = tmp_path / "audit.jsonl"
    assert audit.AuditLog.verify(path) == []
    assert audit.AuditLog.summary(path) == {"valid": True, "journal": "missing", "records": 0, "unresolved": []}
    log = audit.AuditLog(path)
    log.append("request", request_id="a", action="tap")
    log.append("result", request_id="a", status="ok")
    log.append("request", request_id="b", action="swipe")
    log.close()
    assert audit.AuditLog.summary(path) == {"valid": True, "journal": "present", "records": 3, "unresolved": ["b"]}
