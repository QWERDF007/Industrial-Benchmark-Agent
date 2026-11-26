import json
from pathlib import Path
from uuid import uuid4

import pytest

from iad_core.audit.queries import AuditQueries
from iad_core.audit.reports import AuditReports
from iad_core.storage.database import Database


def test_report_migration_preserves_json_html_and_report_commit(native_audit):
    jobs,dataset_id,upstream,role=native_audit
    run_id=jobs.start(dict(submission_id=str(uuid4()),subset_ids=[dataset_id],consistency_job_id=upstream),agent=role)['run_id']
    jobs.cancel(run_id)
    original=AuditQueries(jobs.db).report(run_id).model_dump_json(exclude_computed_fields=True)
    from tests.audit_support import report_submission
    from iad_core.audit.report_models import AuditStoredReport
    result=AuditStoredReport(**report_submission()).model_dump_json()
    with jobs.db.connection() as connection:
        connection.execute('ALTER TABLE audit_workflow_runs ADD COLUMN summary_json TEXT')
        connection.execute('ALTER TABLE audit_workflow_runs ADD COLUMN report_html TEXT')
        connection.execute('ALTER TABLE audit_report_runs ADD COLUMN result_json TEXT')
        connection.execute('UPDATE audit_workflow_runs SET summary_json=?,report_html=? WHERE job_id=?',
            (original,'<html>保存的报告</html>',run_id))
        connection.execute('UPDATE audit_report_runs SET result_json=? WHERE job_id=?',(result,run_id))
    reopened=Database(jobs.db.db_path)
    try:
        with reopened.connection() as connection:
            row=connection.execute('SELECT summary_ref,export_ref FROM audit_workflow_runs WHERE job_id=?',(run_id,)).fetchone()
            assert json.loads(reopened.report_artifacts.read(run_id,row['summary_ref']))==json.loads(original)
            assert reopened.report_artifacts.read(run_id,row['export_ref'])=='<html>保存的报告</html>'
            assert {'summary_json','report_html'}.isdisjoint(r[1] for r in connection.execute('pragma table_info(audit_workflow_runs)'))
        assert AuditReports(reopened).session(run_id).result.conclusion==json.loads(result)['conclusion']
    finally:
        reopened.close()


def test_database_backup_contains_report_files_and_committed_deletion_retires_them(native_audit,tmp_path):
    jobs,dataset_id,upstream,role=native_audit
    run_id=jobs.start(dict(submission_id=str(uuid4()),subset_ids=[dataset_id],consistency_job_id=upstream),agent=role)['run_id']
    jobs.cancel(run_id)
    AuditReports(jobs.db).finalize(run_id)
    exported=AuditQueries(jobs.db).export(run_id)
    original=Path(exported['summary_path']).read_bytes()
    backup=tmp_path/'backup'/'audit.db'
    jobs.db.backup(str(backup))
    copied=Database(str(backup))
    try:
        with copied.connection() as connection:
            reference=connection.execute('SELECT summary_ref FROM audit_workflow_runs WHERE job_id=?',(run_id,)).fetchone()[0]
        assert copied.report_artifacts.path(run_id,reference).read_bytes()==original
    finally:
        copied.close()
    directory=jobs.db.report_artifacts.directory(run_id)
    with pytest.raises(RuntimeError),jobs.db.connection() as connection:
        connection.execute('DELETE FROM job_runs WHERE job_id=?',(run_id,))
        raise RuntimeError('rollback')
    assert directory.exists()
    with jobs.db.connection() as connection:
        connection.execute('DELETE FROM job_runs WHERE job_id=?',(run_id,))
    assert not directory.exists()
    assert Path(str(backup)+'.reports').is_dir()


def test_failed_file_publication_keeps_report_metadata_retryable(native_audit,monkeypatch):
    import iad_core.storage.report_artifacts as storage
    jobs,dataset_id,upstream,role=native_audit
    run_id=jobs.start(dict(submission_id=str(uuid4()),subset_ids=[dataset_id],consistency_job_id=upstream),agent=role)['run_id']
    jobs.cancel(run_id)
    with monkeypatch.context() as patch:
        patch.setattr(storage.os,'replace',lambda *args: (_ for _ in ()).throw(OSError('disk unavailable')))
        with pytest.raises(OSError,match='disk unavailable'):
            AuditReports(jobs.db).finalize(run_id)
    with jobs.db.connection() as connection:
        assert connection.execute('SELECT summary_ref,export_ref FROM audit_workflow_runs WHERE job_id=?',(run_id,)).fetchone()[:]==(None,None)
    assert not list(jobs.db.report_artifacts.directory(run_id).glob('*.tmp'))
    AuditReports(jobs.db).finalize(run_id)
    assert Path(AuditQueries(jobs.db).export(run_id)['path']).is_file()
