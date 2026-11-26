import base64
import json
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO

from iad_core.evidence.images import EvidenceImages
from iad_core.workbench.audit_result_models import AuditRunReport
from iad_core.audit.queries import AuditQueries


class AuditHtmlReport:
    data_tag = '<script id="audit-report-data" type="application/json">'

    def __init__(self, results: AuditQueries):
        self.results = results

    def export(self, run_id: str, *, report: AuditRunReport | None = None) -> str:
        report = report or self.results.report(run_id)
        if report.status in ('PENDING', 'RUNNING'):
            raise ValueError('请等待作业结束后导出冻结报告')
        return self.results.db.report_artifacts.write(run_id, lambda output: self.write(output, report), 'html')

    def write(self, output: BinaryIO, report: AuditRunReport) -> None:
        retained = EvidenceImages(self.results.db.db_path)
        groups = [*report.evidence_groups.values(),
            *[[image for pair in pairs for image in (pair.main, pair.candidate)] for pairs in report.evidence_pairs.values()]]
        images = {}
        for group in groups:
            for item in group:
                image = item.image
                if not image.is_whole_image or image.representation != 'raw':
                    raise ValueError('报告证据只展示完整原图')
                images[image.sha256] = image
        output.write(('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>模型审计报告</title></head>'
            '<body><div id="audit-offline-root"></div>' + self.data_tag + '{"report":').encode('utf-8'))
        for block in json.JSONEncoder(ensure_ascii=False, separators=(',', ':')).iterencode(report.model_dump(mode='json')):
            output.write(block.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026').encode('utf-8'))
        output.write(b',"images":{')
        for index, (sha, image) in enumerate(images.items()):
            if index:
                output.write(b',')
            output.write((json.dumps(sha) + ':"data:' + image.media_type + ';base64,').encode('ascii'))
            with Path(retained.path(image)).open('rb') as source:
                for block in iter(lambda: source.read(3 * 64 * 1024), b''):
                    output.write(base64.b64encode(block))
            output.write(b'"')
        runtime = files('iad_core.workbench').joinpath('assets/audit-report.js').read_text(encoding='utf-8')
        output.write(('}}</script><script>' + runtime.replace('</script', '<\\/script') + '</script></body></html>').encode('utf-8'))
