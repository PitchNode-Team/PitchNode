import uuid as uuid_lib

from fastapi import APIRouter, HTTPException, Depends
from app.models.evaluation import EvaluationRequest, EvaluationResponse
from app.db.supabase_client import get_supabase
from app.services.scoring import score_answer
from app.db.auth import get_current_user

router = APIRouter(prefix="/evaluations", tags=["evaluations"])

def _as_uuid_or_none(value: str | None) -> str | None:
    if not value:
        return None
    try:
        uuid_lib.UUID(value)
        return value
    except (ValueError, AttributeError, TypeError):
        return None


@router.post("", response_model=EvaluationResponse)
def evaluate_answer(payload: EvaluationRequest, current_user: dict = Depends(get_current_user)):
    """
        Scores one spoken answer using Groq + rubric methodology.
        Steps:
        0. Reject an empty transcript.
        1. Retrieve the session; confirm it belongs to the authenticated user.
        2. Fetch rubric dimensions for this session's interview_type.
        3. Save the transcript (update the question's existing row if any, else
            insert) unscored, and mark the question answered.
        4. Score with Groq; on failure keep the row unscored (scoring_unavailable).
        5. On success, fill in the scores/feedback on that same row.
    """
    supabase = get_supabase()
    user_id = current_user["sub"]


    # 0. Reject empty answers before touching the DB — an empty transcript is
    #    not an answer; saving it would score a meaningless 0.
    if not payload.transcript or not payload.transcript.strip():
        raise HTTPException(status_code=400, detail="Answer is empty")

    # 1. Get the session and verify ownership — an answer may only be written
    #    into a session the authenticated user owns.
    session_result = (
        supabase.table("sessions")
        .select("user_id, interview_type, difficulty")
        .eq("id", payload.session_id)
        .execute()
    )
    if not session_result.data:
        raise HTTPException(status_code=404, detail="Session not found")

    session = session_result.data[0]
    if session["user_id"] != user_id:
        # 404, not 403, so we don't reveal that the session exists.
        raise HTTPException(status_code=404, detail="Session not found")

    interview_type = session["interview_type"]
    difficulty = session.get("difficulty", "medium")

    # 2. Fetch rubric dimensions for this interview type
    rubric_result = (
        supabase.table("rubrics")
        .select("dimension_key, dimension_label, description")
        .eq("interview_type", interview_type)
        .order("order")
        .execute()
    )
    if not rubric_result.data:
        raise HTTPException(status_code=500, detail=f"No rubric found for type: {interview_type}")

    safe_question_id = _as_uuid_or_none(payload.question_id)

    # 3. Persist the transcript FIRST, unscored. If Groq fails afterwards we
    #    still keep the candidate's words (overall_score stays NULL) instead of
    #    losing the answer to a 500.
        #
    #    One answer per question: if this question already has an evaluation
    #    (e.g. "Re-evaluate answer"), overwrite it in place and reset it to
    #    unscored, rather than inserting a second row. Only a linked question
    #    (real UUID) can be deduplicated this way; unlinked answers always insert.
   
    row = {
        "session_id": payload.session_id,
        "question_id": safe_question_id,
        "transcript": payload.transcript,
        "dimension_scores": None,
        "overall_score": None,
        "feedback": None,
    }
    existing = None
    if safe_question_id:
        existing = (
            supabase.table("evaluations")
            .select("id")
            .eq("session_id", payload.session_id)
            .eq("question_id", safe_question_id)
            .limit(1)
            .execute()
        )
    if existing and existing.data:
        evaluation_id = existing.data[0]["id"]
        supabase.table("evaluations").update(row).eq("id", evaluation_id).execute()
    else:
        insert_result = supabase.table("evaluations").insert(row).execute()
        evaluation_id = insert_result.data[0]["id"]

    # Mark the question answered as soon as the answer is SAVED (not only once
    # scored). If Groq fails, the answer still counts as answered so /next moves
    # on instead of re-serving it; "scored vs not" is tracked by overall_score
    # being null. (Fixes the stuck-on-same-question case.)
    if safe_question_id:
        try:
            supabase.table("session_questions").update({"answered": True}).eq(
                "session_id", payload.session_id
            ).eq("question_id", payload.question_id).execute()
        except Exception as e:
            print(f"Warning: failed to mark question answered: {e}")

    # 4. Score using Groq. On failure, leave the saved row unscored and tell the
    #    frontend scoring is unavailable rather than discarding the answer.
    try:
        result = score_answer(
            question_text=payload.question_text,
            transcript=payload.transcript,
            interview_type=interview_type,
            difficulty=difficulty,
            rubric_dimensions=rubric_result.data,
        )
    except Exception as e:
        print(f"Scoring unavailable for evaluation {evaluation_id}: {e}")
        return {
            "scores": None,
            "feedback": "Scoring is temporarily unavailable. Your answer was saved and can be re-evaluated.",
            "scoring_unavailable": True,
        }

    scores = result["scores"]
    # Overall is the mean of the REAL rubric dimensions actually scored, so it
    # matches the per-criterion numbers the results page shows. Fall back to the
    # legacy 4-bucket mean only if no dimension scores came back.
    dimension_scores = result.get("dimension_scores") or {}
    dim_values = [float(v) for v in dimension_scores.values() if isinstance(v, (int, float))]
    if dim_values:
        overall = round(sum(dim_values) / len(dim_values), 1)
    else:
        overall = round(sum(scores.values()) / len(scores), 1)

    # 5. Scoring succeeded — fill in the row we already inserted.
    supabase.table("evaluations").update({
        "dimension_scores": result["dimension_scores"],
        "overall_score": overall,
        "feedback": result["feedback"],
    }).eq("id", evaluation_id).execute()

