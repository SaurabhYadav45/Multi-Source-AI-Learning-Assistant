# app/api/chat.py
"""
API Router for chat-related endpoints.
Handles model discovery and conversational enquiries from students, orchestrating
similarity search retrievals and LLM generation (DeepSeek default, Gemini).
"""

import json
from typing import Optional
from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from app.schemas import ChatRequest, ChatResponse, QuizRequest
from app.services.llm import (
    DEFAULT_MODEL,
    generate_rag_response,
    generate_rag_response_stream,
    generate_quiz_questions,
    get_available_models,
    get_chat_llm,
    resolve_model_id,
)
from app.services.limiter import limiter


router = APIRouter()


@router.get("/models")
async def list_models():
    """
    Model Discovery Endpoint.
    Exposes supported LLM providers (DeepSeek default, Gemini) and whether
    each provider's API key is configured so the frontend can display status indicators.
    """
    return {
        "default_model": DEFAULT_MODEL,
        "models": get_available_models(),
    }


@router.post("/chat", response_model=ChatResponse)
@limiter.limit("5/minute")
async def chat_with_context(chat_request: ChatRequest, request: Request):
    """
    Standard HTTP POST chat endpoint.
    Retrieves matching document chunks from the vector store and generates a fully grounded
    response using the selected model (defaults to DeepSeek).
    """
    if not chat_request.session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    if not chat_request.message.strip():
        raise HTTPException(status_code=400, detail="message is required")

    try:
        rag_output = await generate_rag_response(
            query=chat_request.message,
            session_id=chat_request.session_id.strip(),
            history=chat_request.history,
            model=chat_request.model,
        )

        return ChatResponse(
            status="success",
            answer=rag_output["answer"],
            citations=rag_output["citations"],
            model=rag_output["model"],
        )

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"RAG Engine failed to process chat: {str(e)}")


async def event_generator(chat_request: ChatRequest):
    """
    Asynchronous SSE event generator wrapper.
    Serializes citation packets, token deltas, and runtime stream errors into the
    Server-Sent Events wire format: "data: <json_payload>\\n\\n".
    """
    try:
        async for chunk in generate_rag_response_stream(
            query=chat_request.message,
            session_id=chat_request.session_id.strip(),
            history=chat_request.history,
            model=chat_request.model,
        ):
            yield f"data: {json.dumps(chunk)}\n\n"
    except Exception as e:
        # Emit structured error events so the frontend reader can surface the failure in-bubble
        yield f"data: {json.dumps({'type': 'error', 'detail': str(e)})}\n\n"


@router.post("/chat/stream")
@limiter.limit("5/minute")
async def chat_with_context_stream(chat_request: ChatRequest, request: Request):
    """
    Streaming HTTP POST chat endpoint.
    Initiates a token-by-token text stream back to the client using Server-Sent Events.
    Yields citations first, followed by text tokens.
    """
    if not chat_request.session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    if not chat_request.message.strip():
        raise HTTPException(status_code=400, detail="message is required")

    # Validate model & API key before opening the SSE stream so missing credentials
    # fail fast with a standard HTTP 400 JSON error instead of failing mid-stream.
    try:
        resolved_model = resolve_model_id(chat_request.model)
        get_chat_llm(model=resolved_model)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return StreamingResponse(
        event_generator(chat_request),
        media_type="text/event-stream",
    )


@router.post("/sessions/{session_id}/quiz")
@limiter.limit("5/minute")
async def get_quiz(
    session_id: str,
    request: Request,
    model: Optional[str] = Query(None, description="Optional model override: deepseek or gemini"),
    quiz_request: Optional[QuizRequest] = Body(default=None),
):
    """
    Auto-generates a 5-question multiple-choice quiz based on the session's uploaded files.
    Accepts optional model selection via JSON body or query parameter (defaults to DeepSeek).
    """
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")

    selected_model = model or (quiz_request.model if quiz_request else None)
    try:
        quiz_data = await generate_quiz_questions(session_id.strip(), model=selected_model)
        return quiz_data
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate quiz: {str(e)}")
