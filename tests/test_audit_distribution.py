from pathlib import Path
import json
from uuid import uuid4

import pytest

from iad_core.consistency.agent_jobs import ConsistencyAgentJobs
from iad_core.dataset.registry import DatasetRegistry


@pytest.fixture
def distribution_audit(native_audit, tmp_path):
    jobs, dataset_id, _, role = native_audit
    shapes = [
        [('edge', [0, 0, 32, 24]), ('edge', [32, 24, 96, 72]), ('hole', [120, 90, 136, 114])],
        [('edge', [0, 0, 32, 48])],
    ]
    for index, annotations in enumerate(shapes):
        (tmp_path / 'labels' / f'part-{index}.json').write_text(json.dumps(dict(
            imageWidth=320, imageHeight=240, shapes=[dict(shape_type='rectangle', label=label,
                points=[box[:2], box[2:]]) for label, box in annotations])))
    DatasetRegistry(jobs.db).rescan(dataset_id)
    checks = ConsistencyAgentJobs(jobs.runtime)
    upstream = checks.start(dict(submission_id=str(uuid4()), dataset_ids=[dataset_id], mode='exact'))['run_id']
    for anchor in checks.anchors(upstream):
        checks.session_created(upstream, anchor.anchor_id)
        assert checks.retrieve(upstream, anchor.anchor_id).candidates == []
        checks.submit_empty(upstream, anchor.anchor_id)
    jobs.runtime.jobs.finish_external(upstream)
    run_id = jobs.start(dict(submission_id=str(uuid4()), subset_ids=[dataset_id],
        consistency_job_id=upstream), agent=role)['run_id']
    return jobs, dataset_id, run_id


def test_distribution_tool_counts_original_boxes_and_unique_images_from_frozen_inputs(distribution_audit, tmp_path):
    from iad_core.audit.operations import audit_agent_distribution

    jobs, dataset_id, run_id = distribution_audit
    result = audit_agent_distribution(dict(run_id=run_id), jobs.db.db_path)
    assert result['image_count'] == 6
    assert 'category_area_samples' not in result
    assert result['annotation_count'] == 4
    assert result['invalid_annotation_count'] == 0
    assert result['classes'] == [dict(category='edge', image_count=2, annotation_count=3),
        dict(category='hole', image_count=1, annotation_count=1)]
    assert sum(cell[2] for cell in result['heatmaps']['image_dimensions']['cells']) == 6
    assert sum(cell[2] for cell in result['heatmaps']['box_dimensions']['cells']) == 4
    assert sum(cell[2] for cell in result['heatmaps']['relative_box_dimensions']['cells']) == 4
    assert result['instance_counts'] == {'0': 4, '1': 1, '3': 1}
    filtered = audit_agent_distribution(dict(run_id=run_id, query=dict(dataset_id=dataset_id, category='edge')), jobs.db.db_path)
    assert (filtered['image_count'], filtered['annotation_count']) == (2, 3)
    assert filtered['classes'] == [dict(category='edge', image_count=2, annotation_count=3)]
    assert filtered['heatmaps']['box_dimensions']['x_edges'] == result['heatmaps']['box_dimensions']['x_edges']

    (tmp_path / 'labels' / 'part-0.json').write_text(json.dumps(dict(shapes=[])))
    DatasetRegistry(jobs.db).rescan(dataset_id)
    assert audit_agent_distribution(dict(run_id=run_id), jobs.db.db_path) == result


def test_box_dimension_heatmaps_expand_small_instances_without_dropping_extremes(distribution_audit):
    from iad_core.audit.distribution import AuditDistributions
    from iad_core.audit.distribution_models import AuditDistributionQuery
    from iad_core.storage.models import Annotation

    jobs, dataset_id, run_id = distribution_audit
    manifest = jobs.snapshot(run_id).manifest
    record = manifest.records[0]
    annotations = [Annotation(annotation_id=f'box-{index}', sample_id=record.sample.sample_id,
        raw_label='edge', annotation_type='bbox', bbox=[0, 0, width, width / 2])
        for index, width in enumerate([.5, 1, 2, 4, 16, 2048])]
    record = record.model_copy(update={'sample': record.sample.model_copy(update={'width': 4096, 'height': 4096}),
        'annotations': annotations})
    source = AuditDistributions(manifest.model_copy(update={'records': [record]}))
    heatmap = source.view().heatmaps['box_dimensions']
    assert [heatmap.x_edges[index] for index in [0, 8, 16, 24, 32]] == pytest.approx([.5, 4, 32, 256, 2048])
    assert [heatmap.y_edges[index] for index in [0, 8, 16, 24, 32]] == pytest.approx([.25, 2, 16, 128, 1024])
    assert sum(count for _, _, count in heatmap.cells) == 6
    assert len(heatmap.cells) == 6
    assert (31, 31, 1) in heatmap.cells
    filtered = source.view(AuditDistributionQuery(dataset_id=dataset_id, category='edge')).heatmaps['box_dimensions']
    assert filtered == heatmap
    assert source.geometry().annotation_count == 6
    assert source.geometry().relative_width.maximum == .5

    for selected, expected in [([annotations[0]], 1), ([], 0)]:
        uniform = AuditDistributions(manifest.model_copy(update={'records': [record.model_copy(update={'annotations': selected})]}))
        view = uniform.view().heatmaps['box_dimensions']
        assert sum(count for _, _, count in view.cells) == expected
        assert all(right > left for left, right in zip(view.x_edges, view.x_edges[1:]))
        if expected:
            assert view.x_edges[0] > 0 and view.y_edges[0] > 0


def test_distribution_tool_computes_quantiles_density_and_full_frequency_counts(distribution_audit):
    from iad_core.audit.operations import audit_agent_distribution

    jobs, _, run_id = distribution_audit
    result = audit_agent_distribution(dict(run_id=run_id), jobs.db.db_path)
    area = result['summaries']['relative_area']
    assert area['minimum'] == pytest.approx(.005)
    assert area['q25'] == pytest.approx(.00875)
    assert area['median'] == pytest.approx(.015)
    assert area['q75'] == pytest.approx(.025)
    assert area['lower_whisker'] == pytest.approx(.005)
    assert area['upper_whisker'] == pytest.approx(.04)
    assert area['outliers'] == []
    assert sum(result['histograms']['relative_area']['counts']) == 4
    assert len(result['histograms']['relative_area']['density']) == 128
    assert all(value >= 0 for _, value in result['histograms']['relative_area']['density'])
    assert result['histograms']['image_aspect_ratio']['density'] == []
    assert result['summaries']['image_aspect_ratio']['median'] == pytest.approx(4 / 3)
    assert result['area_by_category'][0]['category'] == 'edge'
    assert result['area_by_category'][0]['statistics']['median'] == pytest.approx(.02)


def test_report_and_export_share_the_tools_precomputed_filter_results(distribution_audit):
    from iad_core.audit.operations import audit_agent_distribution
    from iad_core.audit.queries import AuditQueries
    from iad_core.audit.reports import AuditReports

    jobs, dataset_id, run_id = distribution_audit
    queries = AuditQueries(jobs.db)
    report = queries.report(run_id)
    assert report.data_distribution.datasets == [dataset_id]
    assert report.data_distribution.categories == ['edge', 'hole']
    area_samples = report.data_distribution.category_area_samples[dataset_id]
    assert sorted(area_samples['edge']) == pytest.approx([.01, .02, .04])
    assert area_samples['hole'] == pytest.approx([.005])
    assert sum(len(values) for values in area_samples.values()) == 4
    for view in report.data_distribution.slices:
        assert view.model_dump(mode='json') == audit_agent_distribution(dict(run_id=run_id,
            query=dict(dataset_id=view.dataset_id, category=view.category)), jobs.db.db_path)
    jobs.cancel(run_id)
    AuditReports(jobs.db).finalize(run_id)
    exported = queries.export(run_id)
    payload = json.loads(Path(exported['path']).read_text().split('<script id="audit-report-data" type="application/json">')[1].split('</script>')[0])
    assert payload['report']['data_distribution'] == report.data_distribution.model_dump(mode='json')

    with jobs.db.connection() as connection:
        reference=connection.execute('SELECT summary_ref FROM audit_workflow_runs WHERE job_id=?',(run_id,)).fetchone()[0]
        summary=json.loads(jobs.db.report_artifacts.read(run_id,reference))
        summary['data_distribution'].pop('category_area_samples',None)
        connection.execute('UPDATE audit_workflow_runs SET summary_ref=? WHERE job_id=?',(jobs.db.report_artifacts.put(run_id,json.dumps(summary)),run_id))
    assert queries.report(run_id).data_distribution == report.data_distribution
    assert Path(queries.export(run_id)['path']).read_text() == Path(exported['path']).read_text()

    with jobs.db.connection() as connection:
        reference=connection.execute('SELECT summary_ref FROM audit_workflow_runs WHERE job_id=?',(run_id,)).fetchone()[0]
        summary=json.loads(jobs.db.report_artifacts.read(run_id,reference))
        summary.pop('data_distribution',None)
        connection.execute('UPDATE audit_workflow_runs SET summary_ref=? WHERE job_id=?',(jobs.db.report_artifacts.put(run_id,json.dumps(summary)),run_id))
    assert queries.report(run_id).data_distribution == report.data_distribution
    assert Path(queries.export(run_id)['path']).read_text() == Path(exported['path']).read_text()


def test_saved_reports_refresh_dimension_bins_from_frozen_instances(distribution_audit):
    from iad_core.audit.queries import AuditQueries
    from iad_core.audit.reports import AuditReports

    jobs, _, run_id = distribution_audit
    queries = AuditQueries(jobs.db)
    jobs.cancel(run_id)
    AuditReports(jobs.db).finalize(run_id)
    expected = queries.report(run_id)
    original_html = Path(queries.export(run_id)['path']).read_text()
    prefix, _, content = original_html.partition('<script id="audit-report-data" type="application/json">')
    original_payload, _, runtime = content.partition('</script>')
    retained_images = json.loads(original_payload)['images']
    with jobs.db.connection() as connection:
        saved = json.loads(jobs.db.report_artifacts.read(run_id, connection.execute('SELECT summary_ref FROM audit_workflow_runs WHERE job_id=?', (run_id,)).fetchone()[0]))
        for view in saved['data_distribution']['slices']:
            view['heatmaps']['box_dimensions'] = {'x_edges': [0, 100], 'y_edges': [0, 100], 'cells': [[0, 0, 999]]}
        stale_html = prefix + '<script id="audit-report-data" type="application/json">' + json.dumps({'report': saved, 'images': retained_images}) + '</script>' + runtime
        connection.execute('UPDATE audit_workflow_runs SET summary_ref=?,export_ref=? WHERE job_id=?', (jobs.db.report_artifacts.put(run_id,json.dumps(saved)), jobs.db.report_artifacts.put(run_id,stale_html,'html'), run_id))
    refreshed = queries.report(run_id)
    assert refreshed.data_distribution == expected.data_distribution
    assert refreshed.quality_score == expected.quality_score
    exported = Path(queries.export(run_id)['path']).read_text()
    payload = json.loads(exported.split('<script id="audit-report-data" type="application/json">')[1].split('</script>')[0])
    assert payload['report']['data_distribution'] == expected.data_distribution.model_dump(mode='json')
    assert payload['images'] == retained_images


def test_distribution_service_handles_empty_cross_filters_and_invalid_geometry(distribution_audit):
    from iad_core.audit.distribution import AuditDistributions
    from iad_core.audit.distribution_models import AuditDistributionQuery
    from iad_core.storage.models import Annotation

    jobs, dataset_id, run_id = distribution_audit
    manifest = jobs.snapshot(run_id).manifest
    first, second, *remaining = manifest.records
    invalid = Annotation(annotation_id='invalid', sample_id=first.sample.sample_id, raw_label='edge',
        annotation_type='bbox', bbox=[5, 0, 5, 10], geometry_status='INVALID')
    first = first.model_copy(update={'annotations': [*first.annotations, invalid]})
    second = second.model_copy(update={'sample': second.sample.model_copy(update={'dataset_id': 'other'})})
    source = AuditDistributions(manifest.model_copy(update={'dataset_ids': [dataset_id, 'other'], 'records': [first, second, *remaining]}))
    whole = source.view()
    assert (whole.image_count, whole.annotation_count, whole.invalid_annotation_count) == (6, 5, 1)
    assert sum(whole.histograms['relative_area'].counts) == 4
    assert source.geometry().annotation_count == 5
    empty = source.view(AuditDistributionQuery(dataset_id='other', category='hole'))
    assert (empty.image_count, empty.annotation_count) == (0, 0)
    assert empty.classes == []
    assert empty.histograms['relative_area'].density == []
    assert empty.heatmaps['box_dimensions'].cells == []
    assert empty.heatmaps['box_dimensions'].x_edges == whole.heatmaps['box_dimensions'].x_edges
    with pytest.raises(ValueError, match='冻结范围'):
        source.view(AuditDistributionQuery(dataset_id='unselected'))


def test_folder_distribution_counts_image_labels_without_inventing_boxes(distribution_audit):
    from iad_core.audit.distribution import AuditDistributions
    from iad_core.audit.distribution_models import AuditDistributionQuery
    from iad_core.storage.models import QualityStatus

    jobs, _, run_id = distribution_audit
    manifest = jobs.snapshot(run_id).manifest
    records = [record.model_copy(update={'dataset_format': 'folder_classification', 'annotations': [],
        'sample': record.sample.model_copy(update={'quality_status': QualityStatus.PASS if index < 4 else QualityStatus.FAIL})})
        for index, record in enumerate(manifest.records)]
    source = AuditDistributions(manifest.model_copy(update={'records': records}))
    result = source.view()
    assert result.annotation_count is None
    assert [(item.category, item.image_count, item.annotation_count) for item in result.classes] == [('FAIL', 2, None), ('PASS', 4, None)]
    assert list(result.heatmaps) == ['image_dimensions']
    assert list(result.histograms) == ['image_aspect_ratio']
    assert result.instance_counts == {} and result.area_by_category == []
    assert source.view(AuditDistributionQuery(category='FAIL')).image_count == 2


def test_boxplot_whiskers_outliers_and_normalized_upper_boundary_use_all_original_values(distribution_audit):
    from iad_core.audit.distribution import AuditDistributions
    from iad_core.storage.models import Annotation

    jobs, _, run_id = distribution_audit
    manifest = jobs.snapshot(run_id).manifest
    original = manifest.records[0]
    record = original.model_copy(update={'sample': original.sample.model_copy(update={'width': 100, 'height': 100}),
        'annotations': [Annotation(annotation_id=f'box-{height}', sample_id=original.sample.sample_id,
            annotation_type='bbox', raw_label='edge', bbox=[0, 0, 10, height]) for height in [1, 2, 3, 4, 100]]})
    view = AuditDistributions(manifest.model_copy(update={'records': [record]})).view()
    summary = view.summaries['relative_area']
    assert (summary.q25, summary.median, summary.q75) == pytest.approx((.002, .003, .004))
    assert (summary.lower_whisker, summary.upper_whisker) == pytest.approx((.001, .004))
    assert summary.outliers == [(pytest.approx(.1), 1)]
    heatmap = view.heatmaps['relative_box_dimensions']
    assert sum(count for _, _, count in heatmap.cells) == 5
    assert sum(count for _, y, count in heatmap.cells if y == len(heatmap.y_edges) - 2) == 1


def test_polygon_and_rectangle_instances_share_statistics_without_rasterizing(distribution_audit):
    from iad_core.audit.distribution import AuditDistributions
    from iad_core.audit.distribution_models import AuditDistributionQuery
    from iad_core.storage.models import Annotation

    jobs, dataset_id, run_id = distribution_audit
    manifest = jobs.snapshot(run_id).manifest
    record = manifest.records[0]
    sample = record.sample.model_copy(update={'width': 100, 'height': 100})
    annotations = [
        Annotation(annotation_id='triangle', sample_id=sample.sample_id, raw_label='edge',
            annotation_type='polygon', polygon=[[0, 0], [20, 0], [0, 20]]),
        Annotation(annotation_id='rectangle', sample_id=sample.sample_id, raw_label='edge',
            annotation_type='bbox', bbox=[0, 0, 20, 20]),
        Annotation(annotation_id='invalid', sample_id=sample.sample_id, raw_label='hole',
            annotation_type='polygon', polygon=[[0, 0], [10, 10], [20, 20]]),
    ]
    source = AuditDistributions(manifest.model_copy(update={'records': [
        record.model_copy(update={'sample': sample, 'annotations': annotations}),
        manifest.records[-1].model_copy(update={'annotations': []}),
    ]}))
    view = source.view()
    assert view.annotation_count == 3
    assert view.geometry_types == {'bbox': 1, 'polygon': 2}
    assert view.invalid_annotation_count == 1
    assert view.unannotated_images == 1
    assert source.category_area_samples() == {dataset_id: {'edge': pytest.approx([.02, .04])}}
    assert [(row.category, row.image_count, row.annotation_count) for row in view.classes] == [('edge', 1, 2), ('hole', 1, 1)]
    assert view.summaries['relative_area'].minimum == pytest.approx(.02)
    assert view.summaries['relative_area'].maximum == pytest.approx(.04)
    assert sum(view.histograms['relative_area'].counts) == 2
    assert source.geometry().annotation_count == 3
    assert source.geometry().annotated_images == 1
    assert source.geometry().invalid_annotation_count == 1
    edge = source.view(AuditDistributionQuery(dataset_id=dataset_id, category='edge'))
    assert edge.annotation_count == 2 and edge.classes[0].image_count == 1
    assert edge.geometry_types == {'bbox': 1, 'polygon': 1}
