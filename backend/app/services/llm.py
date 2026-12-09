# app/services/llm.py
"""
Large Language Model (LLM) Service.
Integrates DeepSeek (default: deepseek-v4-pro) and Google Gemini (gemini-4-hydrogen)
via LangChain alongside Google GenAI embeddings for semantic context retrieval,
grounded RAG, streaming SSE responses, source summaries, and MCQ quiz generation.
"""

import os
import re
import json
import asyncio
from typing import List, Dict, Any, Optional, AsyncGenerator, Tuple
from supabase import create_client, Client
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage
from google import genai
from google.genai import types


# ---------------------------------------------------------------------------
# 1. Client & Model Configuration
# ---------------------------------------------------------------------------
supabase_url = os.environ.get("SUPABASE_URL")
supabase_key = os.environ.get("SUPABASE_SERVICE_KEY")
google_api_key = os.environ.get("GOOGLE_API_KEY")

# Validate required variables for vector search & embeddings
if not supabase_url or not supabase_key:
    raise ValueError("Supabase credentials are missing from environment variables.")
if not google_api_key:
    raise ValueError("GOOGLE_API_KEY is missing from environment variables.")

# Supabase Admin Client used to query RPC matching procedures
supabase: Client = create_client(supabase_url, supabase_key)

# Google GenAI client used for 768-dim query embeddings matching Supabase pgvector schema.
# Keeping a single embedding model ensures vector compatibility regardless of which chat LLM
# (DeepSeek or Gemini) the user selects at query time.
client = genai.Client(api_key=google_api_key)
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768

DEFAULT_MODEL = "deepseek"

# Provider definitions used to instantiate LangChain chat models dynamically per request.
# - DeepSeek: deepseek-v4-pro (DeepSeek-V4-Pro, 1M context) via OpenAI-compatible API.
# - Gemini: gemini-4-hydrogen (Gemini 4 Hydrogen, 1M context).
MODEL_REGISTRY: Dict[str, Dict[str, str]] = {
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek",
        "display_name": "DeepSeek V4 Pro",
        "provider": "DeepSeek",
        "env_var": "DEEPSEEK_API_KEY",
        "default_model_name": "deepseek-v4-pro",
        "model_name_env": "DEEPSEEK_MODEL",
        "base_url_env": "DEEPSEEK_BASE_URL",
        "default_base_url": "https://api.deepseek.com",
    },
    "gemini": {
        "id": "gemini",
        "label": "Gemini",
        "display_name": "Gemini 4 Hydrogen",
        "provider": "Google",
        "env_var": "GOOGLE_API_KEY",
        "default_model_name": "gemini-4-hydrogen",
        "model_name_env": "GEMINI_MODEL",
    },
}

MODEL_ALIASES: Dict[str, str] = {
    "deepseek": "deepseek",
    "deepseek-v4-pro": "deepseek",
    "deepseek-flash": "deepseek",
    "gemini": "gemini",
    "google": "gemini",
    "gemini-4-hydrogen": "gemini",
    "gemini-3.5-flash-lite": "gemini",
    "gemini-3.8-flash": "gemini",
}


def resolve_model_id(model: Optional[str]) -> str:
    """Normalizes a model parameter and returns a canonical model ID (default: deepseek)."""
    if not model or not str(model).strip():
        return DEFAULT_MODEL
    normalized = str(model).strip().lower()
    if normalized in MODEL_ALIASES:
        return MODEL_ALIASES[normalized]
    raise ValueError(
        f"Unsupported model '{model}'. Supported models are: deepseek, gemini."
    )


def get_available_models() -> List[Dict[str, Any]]:
    """Returns metadata and configuration status for all supported chat models."""
    models = []
    for model_id, cfg in MODEL_REGISTRY.items():
        api_key = os.environ.get(cfg["env_var"], "").strip()
        model_name = os.environ.get(cfg["model_name_env"], cfg["default_model_name"]).strip() or cfg["default_model_name"]
        models.append({
            "id": model_id,
            "label": cfg["label"],
            "display_name": cfg["display_name"],
            "provider": cfg["provider"],
            "model_name": model_name,
            "is_default": model_id == DEFAULT_MODEL,
            "configured": bool(api_key),
        })
    return models


def get_chat_llm(model: Optional[str] = None, temperature: float = 0.3):
    """Instantiates the LangChain chat model for DeepSeek or Gemini."""
    model_id = resolve_model_id(model)
    cfg = MODEL_REGISTRY[model_id]
    api_key = os.environ.get(cfg["env_var"], "").strip()
    model_name = os.environ.get(cfg["model_name_env"], cfg["default_model_name"]).strip() or cfg["default_model_name"]

    if not api_key:
        raise ValueError(
            f"{cfg['env_var']} is not configured in backend/.env. "
            f"Please add your {cfg['label']} API key or switch to a configured model."
        )

    if model_id == "deepseek":
        base_url = os.environ.get(cfg["base_url_env"], cfg["default_base_url"]).strip() or cfg["default_base_url"]
        # Default reasoning_effort to 'low' for fast (~1s) grounded RAG streaming & lower token spend;
        # override via DEEPSEEK_REASONING_EFFORT=high if deeper reasoning is desired.
        reasoning_effort = os.environ.get("DEEPSEEK_REASONING_EFFORT", "low").strip() or "low"
        return ChatOpenAI(
            model=model_name,
            api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )

    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        temperature=temperature,
        max_retries=1,
    )


def _extract_text_content(content: Any) -> str:
    """Normalizes string or structured block content returned by LangChain models."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


# ---------------------------------------------------------------------------
# 2. Vector Retrieval & RAG Prompt Compilation
# ---------------------------------------------------------------------------
async def retrieve_relevant_chunks(query: str, session_id: str, limit: int = 5) -> List[Dict[str, Any]]:
    """
    Vector Similarity Search.
    1. Embeds the user query using gemini-embedding-001.
    2. Invokes Supabase's SQL match_documents RPC to find the closest cosine matches.
    3. Restricts results strictly to the provided session_id to maintain isolation.
    """
    if not session_id:
        raise ValueError("session_id is required to retrieve context.")

    # Generate vector embedding representation of the search string off the event loop
    emb_response = await asyncio.to_thread(
        lambda: client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=query,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_QUERY",
                output_dimensionality=EMBEDDING_DIMENSIONS,
            ),
        )
    )
    query_vector = emb_response.embeddings[0].values

    # Query Supabase Vector DB using RPC match_documents
    rpc_response = await asyncio.to_thread(
        lambda: supabase.rpc(
            "match_documents",
            {
                "query_embedding": query_vector,
                "match_threshold": 0.3,
                "match_count": limit,
                "filter_session_id": session_id,
            },
        ).execute()
    )

    return rpc_response.data or []


async def _build_rag_context_and_messages(
    query: str,
    session_id: str,
    history: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Retrieves relevant chunks, builds citation metadata, and compiles LangChain messages."""
    history = history or []
    matched_chunks = await retrieve_relevant_chunks(query, session_id=session_id)

    context_elements = []
    citations = []
    seen_sources = set()

    for chunk in matched_chunks:
        meta = chunk.get("metadata") or {}
        context_elements.append(
            f"Content: {chunk['content']}\nSource Metadata: {meta}\n---"
        )
        source_key = (meta.get("source"), meta.get("page"), meta.get("slide"), meta.get("timestamp"))
        if source_key not in seen_sources:
            seen_sources.add(source_key)
            citations.append({
                "source": meta.get("source"),
                "type": meta.get("type"),
                "page": meta.get("page"),
                "slide": meta.get("slide"),
                "timestamp": meta.get("timestamp"),
            })

    context_str = "\n".join(context_elements) if context_elements else "No relevant context found."

    system_instruction = (
        "You are an expert academic learning assistant. Your job is to answer the user's question "
        "using ONLY the provided reference context. If the answer cannot be found in the context, "
        "politely inform the user that the uploaded material does not contain the answer.\n\n"
        "If the user requests an explanation in simple language (e.g., 'explain this in simple terms'), "
        "rephrase and simplify your explanation while keeping it strictly grounded in the context.\n\n"
        "You MUST cite your references inline by mentioning the source name and specific details "
        "directly in the text where the fact is used (e.g., '[book.pdf, Page 12]', '[lecture.pptx, Slide 3]', "
        "or '[video_url, at 14:22]'). Do not invent any citations that are not in the context.\n\n"
        f"--- START REFERENCE CONTEXT ---\n{context_str}\n--- END REFERENCE CONTEXT ---"
    )

    messages: List[Any] = [SystemMessage(content=system_instruction)]
    for msg in history[-6:]:  # Limit history to last 3 conversational turns (6 messages)
        content = msg.get("content")
        if not content or not isinstance(content, str):
            continue
        if msg.get("role") == "user":
            messages.append(HumanMessage(content=content))
        elif msg.get("role") == "assistant":
            messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=query))

    return messages, citations


# ---------------------------------------------------------------------------
# 3. Chat, Streaming, Summary & Quiz Generation
# ---------------------------------------------------------------------------
async def generate_rag_response(
    query: str,
    session_id: str,
    history: Optional[List[Dict[str, Any]]] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Retrieval-Augmented Generation (Standard Flow).
    Retrieves matching document chunks, builds a grounded system prompt,
    appends conversational history, and generates the response with the chosen model.
    """
    resolved_model = resolve_model_id(model)
    selected_llm = get_chat_llm(model=resolved_model, temperature=0.3)
    messages, citations = await _build_rag_context_and_messages(query, session_id, history)

    ai_message = await selected_llm.ainvoke(messages)

    return {
        "answer": _extract_text_content(ai_message.content),
        "citations": citations,
        "model": resolved_model,
    }


async def generate_rag_response_stream(
    query: str,
    session_id: str,
    history: Optional[List[Dict[str, Any]]] = None,
    model: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Retrieval-Augmented Generation (Streaming Flow).
    Validates model configuration, retrieves matching document chunks,
    yields citations first, then streams LLM response tokens.
    """
    resolved_model = resolve_model_id(model)
    selected_llm = get_chat_llm(model=resolved_model, temperature=0.3)
    messages, citations = await _build_rag_context_and_messages(query, session_id, history)

    # 1. Emit the citations first so the client can render citation tags/cards
    yield {"type": "citations", "citations": citations, "model": resolved_model}

    # 2. Iterate and stream text tokens from the selected LangChain chat model
    async for chunk in selected_llm.astream(messages):
        token_text = _extract_text_content(chunk.content)
        if token_text:
            yield {"type": "token", "content": token_text}


async def generate_source_summary(text: str, model: Optional[str] = None) -> str:
    """
    Generates a very short (12-18 words) summary of the document content
    to be displayed in the UI materials checklist.
    Falls back to any configured model if the primary model key is missing.
    """
    if not text.strip():
        return "Empty document."

    snippet = text[:3000]
    messages = [
        SystemMessage(content=(
            "You are a helpful assistant. Write a very short, single-sentence summary "
            "(maximum 12 to 18 words) of the following document snippet, describing its main topic. "
            "Respond ONLY with the summary text, do not write any introductory or extra text."
        )),
        HumanMessage(content=snippet),
    ]

    # Try the user's selected model first, then fall back to the other configured provider
    # so document ingestion still produces a helpful summary even if one provider key is unset.
    candidate_order = [resolve_model_id(model)]
    for fallback_id in ("deepseek", "gemini"):
        if fallback_id not in candidate_order:
            candidate_order.append(fallback_id)

    for candidate in candidate_order:
        try:
            summary_llm = get_chat_llm(model=candidate, temperature=0.3)
            ai_message = await summary_llm.ainvoke(messages)
            summary_text = _extract_text_content(ai_message.content).strip().strip('"')
            if summary_text:
                return summary_text
        except ValueError:
            # Missing API key for this candidate; try next configured model
            continue
        except Exception as e:
            print(f"Failed to generate summary with {candidate}: {e}")
            break

    return "Context successfully processed."


def _parse_quiz_json(raw_content: str) -> Dict[str, Any]:
    """Extracts and validates the quiz JSON payload from LLM output."""
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned)
        cleaned = cleaned.strip()

    try:
        quiz_data = json.loads(cleaned)
    except json.JSONDecodeError:
        # Fallback: extract first JSON object block if the model added surrounding text
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if not match:
            raise ValueError("AI response did not contain valid JSON.")
        quiz_data = json.loads(match.group(0))

    if "questions" not in quiz_data or not isinstance(quiz_data["questions"], list) or not quiz_data["questions"]:
        raise ValueError("Invalid quiz structure generated by AI.")

    validated_questions = []
    for q in quiz_data["questions"]:
        if not isinstance(q, dict):
            continue
        options = q.get("options")
        correct_index = q.get("correct_index")
        if (
            isinstance(q.get("question"), str)
            and isinstance(options, list)
            and len(options) >= 2
            and isinstance(correct_index, int)
            and 0 <= correct_index < len(options)
        ):
            validated_questions.append({
                "question": q["question"],
                "options": [str(opt) for opt in options],
                "correct_index": correct_index,
                "explanation": str(q.get("explanation") or ""),
            })

    if not validated_questions:
        raise ValueError("Quiz questions did not match required format.")

    return {"questions": validated_questions}


async def generate_quiz_questions(session_id: str, model: Optional[str] = None) -> Dict[str, Any]:
    """
    Retrieves a selection of document chunks for the session,
    prompts the chosen model to generate a 5-question multiple-choice quiz in JSON format,
    and returns it.
    """
    if not session_id:
        raise ValueError("session_id is required to generate a quiz.")

    resolved_model = resolve_model_id(model)
    quiz_llm = get_chat_llm(model=resolved_model, temperature=0.5)

    # Retrieve up to 12 chunks from the session to use as context
    try:
        res = await asyncio.to_thread(
            lambda: supabase.table("document_chunks").select("content").eq("session_id", session_id).limit(12).execute()
        )
        chunks = res.data if res.data else []
    except Exception as e:
        print(f"Error fetching chunks for quiz: {e}")
        chunks = []

    if not chunks:
        raise ValueError(
            "No learning materials have been uploaded to this workspace yet. "
            "Please upload a source before starting the quiz."
        )

    context_str = "\n".join([f"Content: {c['content']}\n---" for c in chunks])

    system_instruction = (
        "You are an expert academic learning assistant. Your job is to generate a high-quality "
        "5-question multiple-choice quiz (MCQ) based ONLY on the provided reference context.\n\n"
        "You MUST respond with a single, valid JSON object matching the following structure. "
        "Do not write any markdown code blocks, introductory text, or explanations outside the JSON structure. "
        "The JSON object must contain exactly one key 'questions', which maps to a list of 5 question objects. "
        "Each question object must contain these exact keys:\n"
        "- 'question': (string) the question text.\n"
        "- 'options': (list of 4 strings) the choices.\n"
        "- 'correct_index': (integer, 0 to 3) the index of the correct option.\n"
        "- 'explanation': (string) a detailed explanation explaining why the option is correct, grounded in the context.\n\n"
        f"--- START REFERENCE CONTEXT ---\n{context_str}\n--- END REFERENCE CONTEXT ---"
    )

    messages = [
        SystemMessage(content=system_instruction),
        HumanMessage(content="Generate the 5-question MCQ JSON object now."),
    ]

    try:
        ai_message = await quiz_llm.ainvoke(messages)
        raw_content = _extract_text_content(ai_message.content)
        quiz_data = _parse_quiz_json(raw_content)
        quiz_data["model"] = resolved_model
        return quiz_data
    except Exception as e:
        print(f"Quiz generation failed: {e}")
        raise ValueError(f"AI failed to compile the quiz. Please try again. Detail: {str(e)}")
