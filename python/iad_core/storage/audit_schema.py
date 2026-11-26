from sqlite3 import Connection


def initialize_audit_schema(connection: Connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_workflow_runs (
        job_id TEXT PRIMARY KEY REFERENCES job_runs(job_id) ON DELETE CASCADE,
        snapshot_json TEXT NOT NULL, summary_ref TEXT, export_ref TEXT)''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_upstream_records (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        sample_id TEXT NOT NULL, ordinal INTEGER NOT NULL, record_json TEXT NOT NULL,
        PRIMARY KEY(job_id,sample_id), UNIQUE(job_id,ordinal))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_defect_profiles (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, commit_key TEXT NOT NULL, request_json TEXT NOT NULL,
        profile_json TEXT NOT NULL, PRIMARY KEY(job_id,revision), UNIQUE(job_id,commit_key))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_sample_runs (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        sample_id TEXT NOT NULL REFERENCES samples(sample_id), ordinal INTEGER NOT NULL,
        session_id TEXT NOT NULL UNIQUE, session_created INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL, consistency_json TEXT NOT NULL, result_json TEXT,
        commit_key TEXT, submission_json TEXT, PRIMARY KEY(job_id,sample_id), UNIQUE(job_id,ordinal))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_report_media (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        target_id TEXT NOT NULL, sample_id TEXT NOT NULL, image_json TEXT NOT NULL,
        PRIMARY KEY(job_id,target_id,sample_id))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_sample_media (
        job_id TEXT NOT NULL, target_id TEXT NOT NULL, media_key TEXT NOT NULL,
        sample_id TEXT NOT NULL REFERENCES samples(sample_id),
        media_json TEXT NOT NULL, PRIMARY KEY(job_id,target_id,media_key),
        FOREIGN KEY(job_id,target_id) REFERENCES audit_sample_runs(job_id,sample_id) ON DELETE CASCADE)''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_media_deliveries (
        job_id TEXT NOT NULL, target_id TEXT NOT NULL,
        call_id TEXT NOT NULL REFERENCES model_calls(call_id) ON DELETE CASCADE, evidence_id TEXT NOT NULL,
        PRIMARY KEY(job_id,target_id,call_id,evidence_id),
        FOREIGN KEY(job_id,target_id) REFERENCES audit_sample_runs(job_id,sample_id) ON DELETE CASCADE)''')

    connection.execute('CREATE INDEX IF NOT EXISTS idx_audit_media_call ON audit_media_deliveries(call_id)')
    connection.execute("""CREATE TABLE IF NOT EXISTS audit_report_runs (
        job_id TEXT PRIMARY KEY REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        session_id TEXT NOT NULL UNIQUE, session_created INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'PENDING',
        result_ref TEXT, error TEXT)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS audit_report_commits (
        job_id TEXT NOT NULL REFERENCES audit_report_runs(job_id) ON DELETE CASCADE,
        commit_key TEXT NOT NULL, submission_ref TEXT NOT NULL,
        PRIMARY KEY(job_id,commit_key))""")
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_report_drafts (
        job_id TEXT PRIMARY KEY REFERENCES audit_report_runs(job_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, fields_ref TEXT NOT NULL)''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_observation_notes (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        session_id TEXT NOT NULL, ordinal INTEGER NOT NULL, note_json TEXT NOT NULL,
        PRIMARY KEY(job_id,session_id,ordinal))''')

    connection.execute('DROP TABLE IF EXISTS audit_report_reads')
    for column in ('generation','groups_json'):
        if column in {row[1] for row in connection.execute('PRAGMA table_info(audit_report_runs)')}:
            connection.execute(f'ALTER TABLE audit_report_runs DROP COLUMN {column}')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_image_commits (
        job_id TEXT NOT NULL, sample_id TEXT NOT NULL, commit_key TEXT NOT NULL,
        submission_json TEXT NOT NULL, PRIMARY KEY(job_id,sample_id,commit_key),
        FOREIGN KEY(job_id,sample_id) REFERENCES audit_sample_runs(job_id,sample_id) ON DELETE CASCADE)''')
    if 'result_revision' not in {row[1] for row in connection.execute('PRAGMA table_info(audit_sample_runs)')}:
        connection.execute('ALTER TABLE audit_sample_runs ADD COLUMN result_revision INTEGER NOT NULL DEFAULT 0')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_batches (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        number INTEGER NOT NULL, sample_ids_json TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'PENDING', clues_revision INTEGER, review_revision INTEGER,
        PRIMARY KEY(job_id,number))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_global_versions (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, batch_number INTEGER NOT NULL, commit_key TEXT NOT NULL,
        submission_json TEXT NOT NULL, PRIMARY KEY(job_id,revision), UNIQUE(job_id,commit_key))''')
    if 'request_json' not in {row[1] for row in connection.execute('PRAGMA table_info(audit_global_versions)')}:
        connection.execute('ALTER TABLE audit_global_versions ADD COLUMN request_json TEXT')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_image_versions (
        job_id TEXT NOT NULL, sample_id TEXT NOT NULL, revision INTEGER NOT NULL,
        result_json TEXT NOT NULL, review_id TEXT, PRIMARY KEY(job_id,sample_id,revision),
        FOREIGN KEY(job_id,sample_id) REFERENCES audit_sample_runs(job_id,sample_id) ON DELETE CASCADE)''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_rechecks (
        job_id TEXT NOT NULL, review_id TEXT NOT NULL, batch_number INTEGER NOT NULL,
        sample_id TEXT NOT NULL, result_revision INTEGER NOT NULL,
        request_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING', error TEXT,
        PRIMARY KEY(job_id,review_id),
        FOREIGN KEY(job_id,sample_id) REFERENCES audit_sample_runs(job_id,sample_id) ON DELETE CASCADE)''')
    if 'workflow_version' not in {row[1] for row in connection.execute('PRAGMA table_info(audit_rechecks)')}:
        connection.execute('ALTER TABLE audit_rechecks ADD COLUMN workflow_version INTEGER NOT NULL DEFAULT 0')
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS audit_recheck_active_image ON audit_rechecks(job_id,sample_id) "
        "WHERE workflow_version>=6 AND state IN ('PENDING','RUNNING')")
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_master_reads (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        call_id TEXT NOT NULL REFERENCES model_calls(call_id) ON DELETE CASCADE,
        sample_id TEXT NOT NULL, result_revision INTEGER NOT NULL,
        PRIMARY KEY(job_id,call_id,sample_id,result_revision))''')
    connection.execute('''CREATE TABLE IF NOT EXISTS audit_master_media_deliveries (
        job_id TEXT NOT NULL REFERENCES audit_workflow_runs(job_id) ON DELETE CASCADE,
        call_id TEXT NOT NULL REFERENCES model_calls(call_id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL, PRIMARY KEY(job_id,call_id,evidence_id))''')
    connection.execute('CREATE INDEX IF NOT EXISTS idx_audit_master_read_call ON audit_master_reads(call_id)')
    connection.execute('CREATE INDEX IF NOT EXISTS idx_audit_master_media_call ON audit_master_media_deliveries(call_id)')

    from iad_core.storage.report_artifacts import ReportArtifacts
    ReportArtifacts(connection.execute('PRAGMA database_list').fetchone()[2]).migrate(connection)
