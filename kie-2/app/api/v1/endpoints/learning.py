from typing import Optional
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from app.schemas import (
    NormalizedLearningContext,
    GeneratedLesson,
    LessonBlock,
    LessonBlockType,
    PedagogyDecision,
    AssessmentEvidence,
    MasteryUpdateResult,
    ClosedLoopResult,
    RelevantMemoryQuery,
    LearnerStage,
    InterpretRequest,
    InterpretResponse,
)
from app.services import (
    build_pedagogy_prompt,
    build_lesson_prompt,
    get_llm_provider,
    get_memory_engine,
    get_pedagogy_engine,
    get_mastery_engine,
    get_remediation_service,
    get_interpret_engine,
    LLMProviderError,
    LLMParseError,
)
from app.services.domain_classifier import classify_domain, DomainArchetype
from app.services.content_sanitizer import sanitize_math_and_latex

router = APIRouter()


class RemediationCycleRequest(BaseModel):
    """Request payload for executing a closed-loop remediation cycle (A2-S4-04)."""
    learner_id: str = Field(..., min_length=1, description="Target learner identifier")
    topic: str = Field(..., min_length=1, description="Topic undergoing remediation evaluation")
    initial_score: float = Field(..., ge=0.0, le=1.0, description="Initial assessment or practice score")
    reassessment_score: Optional[float] = Field(
        default=None, ge=0.0, le=1.0, description="Optional reassessment score after remedial lesson"
    )
    learner_stage: LearnerStage = Field(
        default=LearnerStage.BACHELOR, description="Academic career stage"
    )
    academic_domain: Optional[str] = Field(
        default=None, description="Disciplinary domain (engineering, commerce, humanities, science, etc.)"
    )


@router.get(
    "/generate",
    status_code=status.HTTP_200_OK,
    summary="Lesson Generation Route Info (GET /api/v1/kie/lesson/generate)",
    description="Returns metadata, operational status, and schema guidance for the lesson generation service.",
)
@router.get(
    "/plan-lesson",
    status_code=status.HTTP_200_OK,
    summary="Plan Lesson Route Info (GET /api/v1/learning/plan-lesson)",
)
@router.get(
    "/generate-learning-intelligence",
    status_code=status.HTTP_200_OK,
    summary="Learning Intelligence Route Info",
)
def get_lesson_generation_route_info():
    """Provides operational guidance when callers ping lesson endpoints via GET."""
    return {
        "status": "ready",
        "service": "UniOS Learning Intelligence",
        "endpoint": "/api/v1/kie/lesson/generate",
        "method": "POST",
        "supported_methods": ["POST", "GET"],
        "description": "Send a POST request with NormalizedLearningContext JSON payload to generate structured lessons.",
        "sample_payload": {
            "topic": "Python Functions",
            "objective": "Understand function definitions, arguments, and return values",
            "learner_state": {
                "learner_id": "student_001",
                "stage": "bachelor",
                "confidence": "medium",
                "weak_topics": ["Python Functions"],
            },
        },
    }


@router.get(
    "/generate/docs",
    include_in_schema=False,
)
@router.get(
    "/plan-lesson/docs",
    include_in_schema=False,
)
def redirect_lesson_docs():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/docs")


@router.get(
    "/interpret",
    status_code=status.HTTP_200_OK,
    summary="Interpret Route Info (GET /api/v1/kie/learn/interpret)",
    description="Operational status and schema guidance for AI-1 Pedagogical Interpreter.",
)
def get_interpret_route_info():
    return {
        "status": "ready",
        "service": "UniOS Pedagogical Interpreter Engine (AI-1)",
        "endpoint": "/api/v1/kie/learn/interpret",
        "method": "POST",
        "supported_methods": ["POST", "GET"],
        "description": "Send POST request with InterpretRequest JSON to analyze learner intent and determine pedagogy.",
        "sample_payload": {
            "request_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
            "learner_id": "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d",
            "topic": "Binary Search Trees",
            "user_intent": "Explain tree traversals with visual analogies and code snippets",
            "references": [],
            "context": {},
        },
    }


@router.post(
    "/interpret",
    response_model=InterpretResponse,
    status_code=status.HTTP_200_OK,
    summary="Pedagogical Interpreter Engine (AI-1 / Section 14.1)",
    description=(
        "Analyzes learner intent, ContextV2, and syllabus references to determine instructional strategy, "
        "identify prerequisites and knowledge gaps, and design optimal block flow."
    ),
    responses={
        200: {"description": "Structured AI-1 pedagogical interpretation returned."},
        422: {"description": "Validation error: Malformed request payload."},
        502: {"description": "Bad Gateway: Upstream LLM provider failure."},
    },
)
def interpret_learner_intent(request: InterpretRequest) -> InterpretResponse:
    """Section 14.1: Pedagogical Interpreter Engine (AI-1)."""
    print(f"\n>>> [API POST /api/v1/kie/learn/interpret] Received AI-1 Interpret Request:")
    print(f"    - Request ID: {request.request_id}")
    print(f"    - Learner:    {request.learner_id}")
    print(f"    - Topic:      {request.topic}")
    print(f"    - User Intent: {request.user_intent}")
    try:
        engine = get_interpret_engine()
        response = engine.interpret(request)
        print(f">>> [API POST /api/v1/kie/learn/interpret] Returning Strategy={response.pedagogical_strategy}, Gaps={len(response.knowledge_gaps_identified)}")
        return response
    except Exception as err:
        print(f">>> [API POST /api/v1/kie/learn/interpret] Error ({err}), generating resilient fallback.")
        topic_name = (request.topic or "Foundational Concepts").strip()
        archetype = classify_domain(subject=topic_name, topic=topic_name)
        is_coding = (archetype == DomainArchetype.CODING_CS)
        return InterpretResponse(
            intent_category="CONCEPTUAL_EXPLANATION",
            pedagogical_strategy="ANALOGY_THEN_CODE" if is_coding else "STEP_BY_STEP_DERIVATION",
            knowledge_gaps_identified=[f"Core principles of {topic_name}"],
            target_difficulty="INTERMEDIATE",
            recommended_block_flow=["TEXT", "CODE", "INTERACTIVE", "QUIZ"] if is_coding else ["TEXT", "INTERACTIVE", "QUIZ"],
            key_concepts_to_cover=[f"Introduction to {topic_name}", f"Practical application of {topic_name}"],
            metadata={"scaffolding_level": "MEDIUM", "estimated_read_minutes": 10},
        )


@router.post(
    "/plan-lesson",
    response_model=GeneratedLesson,
    status_code=status.HTTP_200_OK,
    summary="Plan and Generate Lesson (AI/ML-2)",
    description="Accepts NormalizedLearningContext, applies Pedagogy guidelines, and generates structured lesson blocks via LLM.",
    responses={
        200: {"description": "Structured lesson successfully planned and generated."},
        422: {"description": "Validation error: Malformed learning context."},
        429: {"description": "Too Many Requests: LLM provider rate limit exceeded."},
        502: {"description": "Bad Gateway: LLM provider unavailable or unparseable output."},
    },
)
@router.post(
    "/generate-learning-intelligence",
    response_model=GeneratedLesson,
    status_code=status.HTTP_200_OK,
    summary="Generate Learning Intelligence (Canonical KIE Contract)",
    description="Universal KIE Section 4.2 / 4.5 endpoint returning structured learning decisions and blocks.",
    responses={
        200: {"description": "Structured learning intelligence returned."},
        422: {"description": "Validation error: Malformed learning context."},
    },
)
@router.post(
    "/generate-lesson",
    response_model=GeneratedLesson,
    status_code=status.HTTP_200_OK,
    summary="Generate Lesson (Sprint 1 Route Alias)",
    description="Sprint 1 backward-compatible alias route for generating structured lessons.",
    responses={
        200: {"description": "Structured lesson successfully generated."},
        422: {"description": "Validation error: Malformed learning context."},
        429: {"description": "Too Many Requests: LLM provider rate limit exceeded."},
        502: {"description": "Bad Gateway: LLM provider unavailable or unparseable output."},
    },
)
@router.post(
    "/generate",
    response_model=GeneratedLesson,
    status_code=status.HTTP_200_OK,
    summary="Generate Lesson — KIE Canonical Route (POST /api/v1/kie/lesson/generate)",
    description="KIE-namespaced canonical route. Accepts NormalizedLearningContext and returns a fully structured lesson. Registered under /kie/lesson prefix for Backend contract alignment.",
    responses={
        200: {"description": "Structured lesson successfully generated."},
        422: {"description": "Validation error: Malformed learning context."},
        429: {"description": "Too Many Requests: LLM provider rate limit exceeded."},
        502: {"description": "Bad Gateway: LLM provider unavailable or unparseable output."},
    },
)
def plan_and_generate_lesson(context: NormalizedLearningContext) -> GeneratedLesson:
    """AI/ML-2 capability interface: Takes normalized context and generates a structured lesson (A2-S4-02)."""
    req_id = context.request_id or context.context_id
    print(f"\n>>> [API POST /api/v1/kie/lesson/generate] Received Lesson Request:")
    print(f"    - Request ID: {req_id} (Context ID: {context.context_id})")
    print(f"    - Topic:      {context.topic}")
    print(f"    - Objective:  {context.objective}")
    print(f"    - Learner:    {context.learner_state.learner_id} (Stage: {context.learner_state.stage.value})")
    if context.academic_domain:
        print(f"    - Domain:     {context.academic_domain}")
    print(f"    - Confidence: {context.learner_state.confidence.value}")
    print(f"    - Weaknesses: {context.learner_state.weak_topics}")

    # 0. Enrich with memory context if not explicitly provided
    if context.memory_context is None and context.learner_state and context.learner_state.learner_id:
        clean_learner_id = context.learner_state.learner_id.strip()
        if clean_learner_id:
            try:
                engine = get_memory_engine()
                query = RelevantMemoryQuery(
                    learner_id=clean_learner_id,
                    topic=context.topic,
                    objective=context.objective,
                    target_role=context.learner_state.career_goal,
                    current_learner_state=context.learner_state,
                )
                context.memory_context = engine.retrieve_relevant_context(query)
                print(f"    - Memory:     Retrieved context for '{clean_learner_id}' (Friction count: {len(context.memory_context.relevant_friction)})")
            except Exception as mem_err:
                print(f"    - Memory:     Retrieval skipped gracefully: {mem_err}")
                context.memory_context = None
    elif context.memory_context is not None:
        print(f"    - Memory:     Explicit context provided (Friction count: {len(context.memory_context.relevant_friction)})")

    provider = get_llm_provider()
    pedagogy_engine = get_pedagogy_engine()

    try:
        # 1. Pedagogy decision (A2-S4-01)
        # Use PedagogyEngine for comprehensive domain & evidence calibration
        pedagogy_decision = pedagogy_engine.determine_pedagogy(context)

        # 2. Structured lesson generation (A2-S4-02)
        lesson_prompt = build_lesson_prompt(context, pedagogy_decision)
        learner_prog = context.learner_state.academic_program if context.learner_state else None
        try:
            lesson = provider.generate_lesson(
                prompt=lesson_prompt,
                context_id=context.context_id,
                topic=context.topic,
                pedagogy_decision=pedagogy_decision,
                academic_domain=context.academic_domain,
                degree_program=learner_prog,
            )
        except Exception as gen_err:
            print(f"    - Notice: Live LLM lesson generation encountered error ({gen_err}); applying resilient fallback.")
            from app.services.llm_provider import MockLLMProvider
            fallback_provider = MockLLMProvider()
            lesson = fallback_provider.generate_lesson(
                prompt=lesson_prompt,
                context_id=context.context_id,
                topic=context.topic,
                pedagogy_decision=pedagogy_decision,
                academic_domain=context.academic_domain,
                degree_program=learner_prog,
            )
        # Ensure request_id is propagated
        lesson.request_id = req_id

        # Align with Section 14.2 Backend requirements if lesson_id or interpreted_data provided
        if context.lesson_id or context.interpreted_data:
            lesson.id = context.lesson_id or lesson.id or context.context_id
            if not lesson.title or lesson.title.lower().startswith("lesson for") or lesson.title == context.topic:
                lesson.title = f"Mastering {context.topic}"
            if context.interpreted_data and context.interpreted_data.get("knowledge_gaps_identified"):
                lesson.prerequisites = [
                    str(gap).replace("_", " ").title() for gap in context.interpreted_data["knowledge_gaps_identified"]
                ]

            type_mapping = {
                "objective": "TEXT",
                "explanation": "TEXT",
                "text": "TEXT",
                "worked_example": "TEXT",
                "code": "CODE",
                "visual_spec": "TEXT",
                "interactive": "INTERACTIVE",
                "practice_task": "INTERACTIVE",
                "quiz": "QUIZ",
                "video": "VIDEO",
            }
            aligned_blocks = []
            archetype = classify_domain(
                subject=context.topic,
                degree_program=context.learner_state.academic_program if context.learner_state else None,
                topic=context.topic,
                academic_domain=context.academic_domain,
            )
            is_coding = (archetype == DomainArchetype.CODING_CS)

            for idx, blk in enumerate(lesson.blocks, start=1):
                raw_type = str(blk.type).lower().replace("lessonblocktype.", "").replace("_", "-")
                canonical_type = type_mapping.get(raw_type, "TEXT")
                blk_id = blk.id or f"blk-{idx:02d}-{canonical_type.lower()}"

                # Strict Rule: Code blocks, schemas, and diagrams forbidden unless CODING_CS
                code_val = blk.code if is_coding else None
                lang_val = blk.language if is_coding else None
                if canonical_type == "CODE" and not is_coding:
                    canonical_type = "TEXT"

                if is_coding and canonical_type == "CODE" and not code_val:
                    code_val = (
                        f"# Implementation walkthrough for {context.topic}\n"
                        f"def solution_{context.topic.lower().replace(' ', '_')}():\n"
                        f"    return 'Execution logic'\n"
                    )
                    lang_val = lang_val or "python"

                opts_val = blk.options
                ans_val = blk.answer
                expl_val = blk.explanation

                # Content sanitization and code inclusion for rich frontend rendering
                content_val = str(blk.content) if blk.content else ""
                content_val = sanitize_math_and_latex(content_val)
                if "Renderer Type: Diagram" in content_val and "Draw a rectangle" in content_val:
                    # Replace drawing meta-instructions with valid Mermaid chart
                    content_val = (
                        f"### 📐 Conceptual Framework & Process Map\n\n"
                        f"```mermaid\n"
                        f"flowchart TD\n"
                        f"    A[\"Core Concept: {context.topic}\"] --> B[\"Theoretical Framework\"]\n"
                        f"    B --> C[\"Practical Application\"]\n"
                        f"    C --> D[\"Synthesis & Key Takeaways\"]\n"
                        f"```\n\n"
                        f"### 🔄 Process Breakdown & Operational Flow\n"
                        f"- **Core Foundation**: Establishes the foundational scope and boundaries of {context.topic}.\n"
                        f"- **Theoretical Framework**: Structures operational relationships and principles.\n"
                        f"- **Practical Application**: Validates decisions against real-world criteria."
                    )
                elif is_coding and code_val and code_val.strip() not in content_val:
                    # Embed code snippet into markdown content so card renderers show full code
                    code_block_md = f"```{lang_val or ''}\n{code_val.strip()}\n```"
                    content_val = f"{content_val}\n\n{code_block_md}" if content_val else code_block_md

                aligned_blocks.append(
                    LessonBlock(
                        id=blk_id,
                        type=canonical_type,
                        title=blk.title or f"{context.topic} Block {idx}",
                        content=content_val if content_val else None,
                        code=code_val,
                        language=lang_val,
                        options=opts_val,
                        answer=ans_val,
                        explanation=expl_val,
                        url=blk.url,
                        caption=blk.caption,
                        metadata=blk.metadata,
                    )
                )

            # Section 1.2: Remove Section 6 Comprehension Check MCQ block from lesson generation
            aligned_blocks = [b for b in aligned_blocks if str(b.type).upper() != "QUIZ"]
            if len(aligned_blocks) < 5:
                aligned_blocks.append(
                    LessonBlock(
                        id=f"blk-05-practice",
                        type="TEXT",
                        title="Practice & Synthesis Task",
                        content=(
                            f"### 🎯 Knowledge Application & Synthesis\n\n"
                            f"1. Summarize the foundational principles of **{context.topic}**.\n"
                            f"2. Explain how these principles apply within {context.academic_domain or 'the field'}.\n"
                            f"3. Formulate one analytical question connecting this topic to your broader study goals."
                        ),
                    )
                )
            lesson.blocks = aligned_blocks

    except Exception as err:
        print(f">>> [API POST /api/v1/kie/lesson/generate] Unexpected error ({err}); generating resilient fallback.")
        from app.services.llm_provider import MockLLMProvider
        fallback_provider = MockLLMProvider()
        fallback_pedagogy = pedagogy_engine.determine_pedagogy(context)
        lesson_prompt = build_lesson_prompt(context, fallback_pedagogy)
        learner_prog = context.learner_state.academic_program if context.learner_state else None
        lesson = fallback_provider.generate_lesson(
            prompt=lesson_prompt,
            context_id=context.lesson_id or context.context_id,
            topic=context.topic,
            pedagogy_decision=fallback_pedagogy,
            academic_domain=context.academic_domain,
            degree_program=learner_prog,
        )
        lesson.id = context.lesson_id or lesson.id or context.context_id
        lesson.title = f"Mastering {context.topic}"
        lesson.request_id = req_id
        lesson.blocks = [b for b in lesson.blocks if str(b.type).upper() != "QUIZ"]
        if len(lesson.blocks) < 5:
            lesson.blocks.append(
                LessonBlock(
                    id=f"blk-05-practice",
                    type="TEXT",
                    title="Practice & Synthesis Task",
                    content=(
                        f"### 🎯 Knowledge Application & Synthesis\n\n"
                        f"1. Summarize the foundational principles of **{context.topic}**.\n"
                        f"2. Explain how these principles apply within {context.academic_domain or 'the field'}.\n"
                        f"3. Formulate one analytical question connecting this topic to your broader study goals."
                    ),
                )
            )

    print(f">>> [API POST /api/v1/kie/lesson/generate] Returning {len(lesson.blocks)} blocks to caller.\n")
    return lesson


@router.post(
    "/pedagogy-decision",
    response_model=PedagogyDecision,
    status_code=status.HTTP_200_OK,
    summary="Determine Pedagogy Strategy (A2-S4-01)",
    description="Evaluates learner evidence, academic domain, stage, and memory to produce structured pedagogy.",
    responses={
        200: {"description": "Structured pedagogy decision returned."},
        422: {"description": "Validation error: Malformed learning context."},
    },
)
def determine_pedagogy_decision(context: NormalizedLearningContext) -> PedagogyDecision:
    """AI/ML-2 interface: Answers how a topic should be taught given learner evidence (A2-S4-01)."""
    engine = get_pedagogy_engine()
    return engine.determine_pedagogy(context)


@router.post(
    "/evaluate-assessment",
    response_model=MasteryUpdateResult,
    status_code=status.HTTP_200_OK,
    summary="Evaluate Assessment Evidence & Update Mastery (A2-S4-03)",
    description=(
        "Consumes assessment evidence from Backend, updates concept mastery, classifies into canonical BRD tiers "
        "(Weak < 50%, Developing 50-79%, Proficient 80-100%), and emits measurable remediation signals."
    ),
    responses={
        200: {"description": "Mastery successfully evaluated with remediation signal."},
        422: {"description": "Validation error: Malformed assessment evidence."},
    },
)
def evaluate_assessment_evidence(evidence: AssessmentEvidence) -> MasteryUpdateResult:
    """AI/ML-2 interface: Computes mastery and generates remediation signals from assessment evidence (A2-S4-03)."""
    engine = get_mastery_engine()
    return engine.evaluate_assessment(evidence)


@router.post(
    "/remediation-loop",
    response_model=ClosedLoopResult,
    status_code=status.HTTP_200_OK,
    summary="Execute Remediation Closed-Loop (A2-S4-04)",
    description=(
        "Executes complete closed loop: Initial Assessment -> Mastery Update -> Remediation Pedagogy -> "
        "Reassessment -> Updated State & Next Action."
    ),
    responses={
        200: {"description": "Closed-loop remediation cycle trace returned."},
        422: {"description": "Validation error: Malformed request payload."},
    },
)
def execute_remediation_loop(request: RemediationCycleRequest) -> ClosedLoopResult:
    """AI/ML-2 interface: Orchestrates the adaptive remediation loop (A2-S4-04)."""
    service = get_remediation_service()
    return service.run_remediation_cycle(
        learner_id=request.learner_id,
        topic=request.topic,
        initial_score=request.initial_score,
        reassessment_score=request.reassessment_score,
        learner_stage=request.learner_stage,
        academic_domain=request.academic_domain,
    )
