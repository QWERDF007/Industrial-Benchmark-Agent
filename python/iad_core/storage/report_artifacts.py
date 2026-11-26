import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from sqlite3 import Connection
from typing import BinaryIO, Literal

from filelock import FileLock


class ReportArtifacts:
    """Immutable report files referenced by committed database metadata."""

    def __init__(self, db_path: str):
        self.root = Path(str(Path(db_path).resolve()) + '.reports')
        self.lock = FileLock(str(self.root) + '.lock')

    def directory(self, run_id: str) -> Path:
        return self.root / hashlib.sha256(run_id.encode()).hexdigest()

    def path(self, run_id: str, reference: str) -> Path:
        if re.fullmatch(r'[0-9a-f]{64}\.(json|html)', reference) is None:
            raise ValueError('报告文件引用无效')
        return self.directory(run_id) / reference

    def read(self, run_id: str, reference: str) -> str:
        return self.path(run_id, reference).read_text(encoding='utf-8')

    def put(self, run_id: str, content: str, suffix: Literal['json', 'html'] = 'json') -> str:
        return self.write(run_id, lambda output: output.write(content.encode('utf-8')), suffix)

    def write(self, run_id: str, writer: Callable[[BinaryIO], object], suffix: Literal['json', 'html']) -> str:
        directory = self.directory(run_id)
        with self.lock:
            directory.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=directory, suffix='.tmp', delete=False) as output:
                    temporary = Path(output.name)
                    writer(output)
                    output.flush()
                    os.fsync(output.fileno())
                digest = hashlib.sha256()
                with temporary.open('rb') as source:
                    for block in iter(lambda: source.read(1024 * 1024), b''):
                        digest.update(block)
                reference = digest.hexdigest() + '.' + suffix
                destination = self.path(run_id, reference)
                if not destination.exists():
                    os.replace(temporary, destination)
                    for parent in (directory, self.root, self.root.parent):
                        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
                return reference
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def migrate(self, connection: Connection) -> None:
        for table, old, new, suffix in (
            ('audit_workflow_runs', 'report_html', 'export_ref', 'html'),
            ('audit_workflow_runs', 'summary_json', 'summary_ref', 'json'),
            ('audit_report_runs', 'result_json', 'result_ref', 'json'),
            ('audit_report_commits', 'submission_json', 'submission_ref', 'json'),
            ('audit_report_drafts', 'fields_json', 'fields_ref', 'json'),
        ):
            columns = {row[1] for row in connection.execute(f'PRAGMA table_info({table})')}
            if old not in columns:
                continue
            if new not in columns:
                connection.execute(f'ALTER TABLE {table} ADD COLUMN {new} TEXT')
            for rowid, run_id, content in connection.execute(f'SELECT rowid,job_id,{old} FROM {table} WHERE {old} IS NOT NULL'):
                reference = self.put(run_id, content, suffix)
                connection.execute(f'UPDATE {table} SET {new}=? WHERE rowid=?', (reference, rowid))
            connection.execute(f'ALTER TABLE {table} DROP COLUMN {old}')

    def remove(self, run_id: str) -> None:
        with self.lock:
            directory = self.directory(run_id)
            if directory.exists():
                shutil.rmtree(directory)

    def copy_to(self, destination: 'ReportArtifacts') -> None:
        if self.root.exists():
            shutil.copytree(self.root, destination.root)
