import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.plans import get_plan_policy
from app.core.rate_limit import limiter
from app.crud.ai_usage import record_ai_usage
from app.crud.conversation import (
    create_conversation,
    delete_conversation,
    get_conversation_by_id,
    get_user_conversations,
    update_conversation_title,
)
from app.crud.message import create_message, get_messages_by_conversation
from app.models.document import Document
from app.schemas.conversation import ConversationCreate, ConversationResponse, ConversationUpdate
from app.schemas.message import MessageCreate, MessageResponse, ChatReplyResponse
from app.services.ai_service import generate_ai_reply_from_history, stream_ai_reply_from_history
from app.services.ai_tool_loop import generate_ai_reply_with_tools, generate_ai_reply_with_tools_async
from app.services.quota_service import QuotaExceededError, enforce_plan_quota
from app.services.rag_service import RAGError, build_context, retrieve_chunks
from app.tools.bootstrap import get_registry

router = APIRouter(prefix="/conversations", tags=["conversations"])


def enforce_user_plan_quota(db: Session, user, *, additional_tokens: int = 0) -> None:
    try:
        enforce_plan_quota(
            db,
            user_id=user.id,
            policy=get_plan_policy(getattr(user, "role", None)),
            additional_tokens=additional_tokens,
        )
    except QuotaExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc


def _history_with_rag_context(db: Session, *, user_id: int, history_payload: list[dict], query: str, use_rag: bool) -> list[dict]:
    # Ensure current user turn is last — Gemini rejects ending with model.
    # Callers persist the user message before building history, so it may
    # already be the last entry; never send the same turn twice.
    query_msg = {"role": "user", "content": query.strip()} if query and query.strip() else None

    def append(payload: list[dict]) -> list[dict]:
        if query_msg and (not payload or payload[-1] != query_msg):
            return [*payload, query_msg]
        return payload
    if not use_rag:
        return append(history_payload)

    has_documents = (
        db.query(Document.id)
        .filter(Document.user_id == user_id, Document.status == "ready")
        .first()
        is not None
    )
    if not has_documents:
        return append(history_payload)

    try:
        results = retrieve_chunks(db, user_id=user_id, query=query, limit=5)
    except RAGError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="RAG retrieval is temporarily unavailable",
        ) from exc

    context = build_context(results)
    if not context:
        return append(history_payload)

    rag_instruction = (
        "Use the following user-owned document context when it is relevant to the user's request. "
        "Do not claim facts from the context that are not present. If the context is insufficient, say so.\n\n"
        f"{context}"
    )
    return append([{"role": "system", "content": rag_instruction}, *history_payload])


@router.post("", response_model=ConversationResponse, status_code=status.HTTP_201_CREATED)
def create_new_conversation(payload: ConversationCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    return create_conversation(db, user_id=current_user.id, title=payload.title or "New Chat")


@router.get("", response_model=list[ConversationResponse])
def list_my_conversations(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    return get_user_conversations(db, user_id=current_user.id)


@router.get("/{conversation_id}", response_model=ConversationResponse)
def get_conversation(conversation_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return conversation


@router.patch("/{conversation_id}", response_model=ConversationResponse)
def update_conversation(
    conversation_id: int,
    payload: ConversationUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return update_conversation_title(db, conversation, payload.title)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation_route(conversation_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    delete_conversation(db, conversation)
    return None


@router.get("/{conversation_id}/messages", response_model=list[MessageResponse])
def list_conversation_messages(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return get_messages_by_conversation(db, conversation_id)


@router.post(
    "/{conversation_id}/messages",
    response_model=ChatReplyResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(settings.rate_limit_chat)
def send_message(
    request: Request,
    conversation_id: int,
    payload: MessageCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    enforce_user_plan_quota(db, current_user)

    # Do not commit yet: the user turn is persisted in the same transaction
    # as the assistant reply below, so a failed AI call rolls back cleanly
    # and leaves no partial history.
    try:
        user_message = create_message(db, conversation_id=conversation_id, role="user", content=payload.content, commit=False)
    except Exception:
        db.rollback()
        raise

    history_payload = _history_with_rag_context(
        db,
        user_id=current_user.id,
        history_payload=[{"role": m.role, "content": m.content} for m in get_messages_by_conversation(db, conversation_id)],
        query=payload.content,
        use_rag=payload.use_rag,
    )

    try:
        # gemini supports function calling through the OpenAI-compatible loop.
        if settings.ai_provider in {"openai", "llama", "gemini"}:
            ai_result = generate_ai_reply_with_tools(
                history_payload,
                plan=getattr(current_user, "role", "free"),
                confirmed=payload.confirm_tools,
                registry=get_registry(),
            )
        else:
            ai_result = generate_ai_reply_from_history(history_payload)
    except QuotaExceededError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except RuntimeError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc) or "AI service temporarily unavailable",
        ) from exc

    try:
        assistant_message = create_message(db, conversation_id=conversation_id, role="assistant", content=ai_result.content, commit=False)
        record_ai_usage(
            db,
            user_id=current_user.id,
            conversation_id=conversation_id,
            provider="mock" if ai_result.model == "mock" else settings.ai_provider,
            model=ai_result.model,
            input_tokens=ai_result.input_tokens,
            output_tokens=ai_result.output_tokens,
            commit=False,
        )
        enforce_user_plan_quota(
            db,
            current_user,
            additional_tokens=(ai_result.input_tokens or 0) + (ai_result.output_tokens or 0),
        )
        db.commit()
        db.refresh(user_message)
        db.refresh(assistant_message)
    except QuotaExceededError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise

    return ChatReplyResponse(user_message=user_message, assistant_message=assistant_message)


@router.post("/{conversation_id}/messages/stream")
@limiter.limit(settings.rate_limit_chat)
def send_message_stream(
    request: Request,
    conversation_id: int,
    payload: MessageCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    conversation = get_conversation_by_id(db, conversation_id)
    if not conversation or conversation.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    enforce_user_plan_quota(db, current_user)

    # Do not commit yet: the user turn is persisted in the same transaction
    # as the assistant reply below, so a failed AI call rolls back cleanly
    # and leaves no partial history.
    try:
        user_message = create_message(db, conversation_id=conversation_id, role="user", content=payload.content, commit=False)
    except Exception:
        db.rollback()
        raise

    history_payload = _history_with_rag_context(
        db,
        user_id=current_user.id,
        history_payload=[{"role": m.role, "content": m.content} for m in get_messages_by_conversation(db, conversation_id)],
        query=payload.content,
        use_rag=payload.use_rag,
    )

    user_id = current_user.id
    usage = {}

    async def event_stream():
        chunks: list[str] = []
        try:
            # gemini supports function calling through the OpenAI-compatible loop.
            if settings.ai_provider in {"openai", "llama", "gemini"}:
                ai_result = await generate_ai_reply_with_tools_async(
                    history_payload,
                    plan=getattr(current_user, "role", "free"),
                    confirmed=payload.confirm_tools,
                    registry=get_registry(),
                )
                usage.update({
                    "input_tokens": ai_result.input_tokens,
                    "output_tokens": ai_result.output_tokens,
                    "model": ai_result.model,
                })
                for chunk in ai_result.content.split(" "):
                    chunks.append(chunk)
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk + ' '}, ensure_ascii=False)}\n\n"
            else:
                async for chunk in stream_ai_reply_from_history(history_payload, usage):
                    chunks.append(chunk)
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk}, ensure_ascii=False)}\n\n"

            assistant_reply = "".join(chunks).strip()
            if not assistant_reply:
                raise RuntimeError("AI provider returned an empty response")
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            model = usage.get("model")
            if input_tokens is None or output_tokens is None:
                estimated_input = max(1, sum(len(m.get("content", "")) for m in history_payload) // 4)
                estimated_output = max(1, len(assistant_reply) // 4)
                input_tokens = input_tokens if input_tokens is not None else estimated_input
                output_tokens = output_tokens if output_tokens is not None else estimated_output
            if not model:
                model = settings.ai_provider if settings.ai_provider != "mock" else "mock"

            assistant_message = create_message(db, conversation_id=conversation_id, role="assistant", content=assistant_reply, commit=False)
            record_ai_usage(
                db,
                user_id=user_id,
                conversation_id=conversation_id,
                provider="mock" if model == "mock" else settings.ai_provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                commit=False,
            )
            enforce_user_plan_quota(
                db,
                current_user,
                additional_tokens=int(input_tokens) + int(output_tokens),
            )
            db.commit()
            db.refresh(user_message)
            db.refresh(assistant_message)
            yield f"data: {json.dumps({'type': 'done', 'message_id': assistant_message.id}, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            db.rollback()
            raise
        except RuntimeError as exc:
            db.rollback()
            yield f"data: {json.dumps({'type': 'error', 'detail': str(exc)}, ensure_ascii=False)}\n\n"
        except HTTPException as exc:
            db.rollback()
            yield f"data: {json.dumps({'type': 'error', 'detail': str(exc.detail)}, ensure_ascii=False)}\n\n"
        except Exception:
            db.rollback()
            yield f"data: {json.dumps({'type': 'error', 'detail': 'Unable to complete the request'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )
