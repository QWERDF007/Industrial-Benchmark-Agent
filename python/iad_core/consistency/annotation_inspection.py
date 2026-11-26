from typing import Literal, Union

from pydantic import Field, ValidationError, create_model, model_validator

from iad_core.advisory.analysis import AnalysisModel, NonBlankText
from iad_core.advisory.output_validation import repairable_output_error
from iad_core.consistency.agent_review_models import AnchorAssessmentDecision, AnchorObservation, AnchorVisualRequest, AnchorVisualResult, CandidateVisualObservation, GateDispute
from iad_core.consistency.annotation_issues import (ANNOTATION_OBJECT_COUNTS, ACTIVE_ISSUE_TYPES,
    BboxAnnotationIssue, CandidateObjectReference)
from iad_core.consistency.annotation_evaluation import AnnotationEvaluation
from iad_core.consistency.group_models import VisualWindow, ModelVisualWindow
from iad_core.consistency.references import ReferenceAliases
from iad_core.evidence.images import PreparedImageBundle


ReviewIssue = create_model('ReviewIssue', __base__=AnalysisModel, **{
    name: (field.annotation, field) for name, field in BboxAnnotationIssue.model_fields.items() if name != 'media_ids'})


class ContentReviewIssue(ReviewIssue):
    coverage_effect: Literal['material_change'] = Field(
        description=BboxAnnotationIssue.model_fields['coverage_effect'].description)
    coverage_reason: NonBlankText = Field(
        description=BboxAnnotationIssue.model_fields['coverage_reason'].description)


REVIEW_ISSUES = {kind: create_model('ReviewIssue_' + kind,
    __base__=ContentReviewIssue if kind in ('missing_content', 'extra_content') else ReviewIssue,
    type=(Literal[kind], ...),
    main_annotation_ids=(list[str], Field(default_factory=list, min_length=counts.main[0], max_length=counts.main[1])),
    candidate_annotation_ids=(list[str], Field(default_factory=list, min_length=counts.candidate[0], max_length=counts.candidate[1])),
    same_main_object_as=(list[CandidateObjectReference], Field(default_factory=list,
        max_length=None if kind == 'missing_annotation' else 0,
        description=BboxAnnotationIssue.model_fields['same_main_object_as'].description)))
    for kind, counts in ANNOTATION_OBJECT_COUNTS.items() if kind in ACTIVE_ISSUE_TYPES}
SINGLE_CANDIDATE_MISSING_ISSUE = create_model('SingleCandidateMissingIssue',
    __base__=REVIEW_ISSUES['missing_annotation'],
    same_main_object_as=(list[CandidateObjectReference], Field(default_factory=list, max_length=0)))


class AnnotationDecision(AnalysisModel):
    verdict: Literal['EQUIVALENT', 'MATERIAL', 'UNCERTAIN', 'GATE_DISPUTE']
    explanation: NonBlankText = Field(description='两图共用的事实说明；用两图、一侧和另一侧表述具体标注差异，不使用主图、候选或左右图称呼，方向由问题类型和两侧标注引用表达。')
    issues: list[ReviewIssue] = Field(default_factory=list)
    limitations: list[NonBlankText] = Field(default_factory=list, description='只记录本次实际看不清或无法比较的具体部分。')
    disputed_regions: list[str] = Field(default_factory=list,
        description='仅 verdict 为 GATE_DISPUTE 时填写内容争议对应的本候选局部编号；其他判断必须为空列表。差别在完整原图其他位置时也填空列表，在 explanation 写具体位置及差别。')
    disputed_windows: list[ModelVisualWindow] = Field(default_factory=list,
        description='仅GATE_DISPUTE填写。用原图像素给出争议处的小范围窗口，sample_id引用main或当前候选，bbox为[x0,y0,x1,y1]。')

    @model_validator(mode='wrap')
    @classmethod
    def validate_structure(cls, value, handler):
        try:
            result = handler(value)
            texts = [result.explanation, *result.limitations, *[text for issue in result.issues
                for text in (issue.description, issue.coverage_reason or '', issue.review_suggestion, *issue.limitations)]]
            if any(side in text for text in texts for side in ('主图', '候选', '左图', '右图')):
                raise repairable_output_error('annotation_shared_perspective',
                    '说明由两侧共用，须用两图或一侧、另一侧描述可见事实，不使用主图、候选或左右图称呼；保留type和两侧标注引用表达方向。')
            return result
        except ValidationError as error:
            raise repairable_output_error('annotation_structure', str(error)) from error


class AnnotationModelContext:
    def __init__(self, request: AnchorVisualRequest):
        self.request = request
        aliases = {request.anchor_id: 'main', **{identity: 'c' + str(index)
            for index, identity in enumerate(request.candidate_ids)}}
        for source in request.facts['sources'].values():
            side = aliases[source['sample_id']]
            aliases[source['evidence_id']] = side + '_image'
            for index, annotation in enumerate(source['annotations']):
                aliases[annotation['annotation_id']] = side + '_a' + str(index)
        for identity, candidate in request.facts['candidates'].items():
            for index, region in enumerate(candidate.get('gate', {}).get('verified_region_pair_ids', [])):
                aliases[region] = aliases[identity] + '_r' + str(index)
        self.references = ReferenceAliases(aliases)

    def model_context(self) -> dict:
        facts = self.request.facts
        sources = {self.references.public[source['sample_id']]: source for source in facts['sources'].values()}
        return self.references.translate({'facts': {**facts, 'sources': sources}})


class AnnotationInspection:
    def __init__(self, inputs):
        self.inputs = inputs
        self.context = AnnotationModelContext(inputs.request)
        self.references = self.context.references

    def normalize(self, response) -> AnchorVisualResult:
        observations = []
        request = self.inputs.request
        for identity in request.candidate_ids:
            alias = self.references.public[identity]
            decision = getattr(response.reviews, alias)
            media = request.facts['required_image_ids'][identity]
            if decision.verdict == 'GATE_DISPUTE':
                if decision.issues:
                    raise ValueError('资格争议不能同时提交标注差异')
                observation = CandidateVisualObservation(candidate_id=identity, description=decision.explanation,
                    media_ids=media, limitations=decision.limitations, gate_dispute=GateDispute(reason=decision.explanation,
                        region_pair_ids=self.references.translate(decision.disputed_regions, internal=True),
                        windows=[VisualWindow.model_validate(self.references.translate(window.model_dump(), internal=True))
                            for window in decision.disputed_windows]))
            else:
                if decision.disputed_regions or decision.disputed_windows:
                    raise ValueError('普通标注判断不能包含资格争议区域')
                issues = [BboxAnnotationIssue.model_validate({**self.references.translate(issue.model_dump(), internal=True),
                    'media_ids': media}) for issue in decision.issues]
                assessment = AnchorAssessmentDecision(candidate_id=identity, verdict=decision.verdict,
                    explanation=decision.explanation, limitations=decision.limitations, issues=issues)
                observation = CandidateVisualObservation(candidate_id=identity, description=decision.explanation,
                    media_ids=media, limitations=decision.limitations, assessment=assessment)
            observations.append(observation)
        normalized = self.inputs.response_type(observations=observations)
        pending = AnchorObservation(observation_id='pending-validation', request=request, result=normalized)
        for observation in observations:
            if observation.assessment is not None:
                evidence = self.inputs.evidence[observation.candidate_id]
                AnnotationEvaluation.validate(observation.assessment.as_assessment(),
                    (evidence.sources.left, evidence.sources.right), observation.media_ids, observations=[pending],
                    matching=evidence.parameters.matching, gate=self.inputs.gates[observation.candidate_id])
        return normalized

    def plan(self, client):
        inspection = self

        @model_validator(mode='after')
        def validate_reviews(value):
            try:
                inspection.normalize(value)
            except ValueError as error:
                raise repairable_output_error('annotation_decision', str(error)) from error
            return value

        candidates = {}
        source_counts = {source['sample_id']: len(source['annotations'])
            for source in self.inputs.request.facts['sources'].values()}
        for identity in self.inputs.request.candidate_ids:
            issue_models = [model for kind, model in REVIEW_ISSUES.items()
                if ANNOTATION_OBJECT_COUNTS[kind].main[0] <= source_counts[self.inputs.request.anchor_id]
                and ANNOTATION_OBJECT_COUNTS[kind].candidate[0] <= source_counts[identity]]
            if not any(source_counts[other] for other in self.inputs.request.candidate_ids if other != identity):
                issue_models = [SINGLE_CANDIDATE_MISSING_ISSUE if model is REVIEW_ISSUES['missing_annotation']
                    else model for model in issue_models]
            window_type = create_model('DisputedWindow', __base__=ModelVisualWindow,
                sample_id=(Literal['main', self.references.public[identity]], ...))
            regions = tuple(self.references.public[ref] for ref in
                self.inputs.request.facts['candidates'][identity]['gate']['verified_region_pair_ids'])
            verdicts = ('EQUIVALENT', 'MATERIAL', 'UNCERTAIN') + (
                ('GATE_DISPUTE',) if self.inputs.gates[identity].relation != 'pixel_identical' else ())
            decision = create_model('AnnotationDecision', __base__=AnnotationDecision,
                verdict=(Literal[verdicts], ...),
                issues=(list[Union[tuple(issue_models)]] if issue_models else list[ReviewIssue],
                    Field(default_factory=list, max_length=None if issue_models else 0)),
                disputed_regions=(list[Literal[regions]] if regions else list[str], Field(default_factory=list,
                    max_length=len(regions), description=AnnotationDecision.model_fields['disputed_regions'].description)),
                disputed_windows=(list[window_type], Field(default_factory=list,
                    description=AnnotationDecision.model_fields['disputed_windows'].description)))
            candidates[self.references.public[identity]] = (decision, ...)
        decisions = create_model('CandidateReviews', __base__=AnalysisModel, **candidates)
        response_type = create_model('AnnotationReview', __base__=AnalysisModel,
            __validators__={'validate_reviews': validate_reviews}, reviews=(decisions, ...))
        bundles = [PreparedImageBundle(self.references.public.get(bundle.evidence_id, bundle.evidence_id),
            self.references.translate(bundle.context), bundle.images) for bundle in self.inputs.images]
        return client.plan(response_type, self.inputs.prompt, bundles, client.resolve_model(),
            context=self.context.model_context(), system_prompt=self.inputs.system_prompt)
