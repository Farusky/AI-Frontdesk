import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.db import get_db
from app.models import Lead, Message, Tenant

router = APIRouter(prefix="/leads", tags=["routing"])

LOCK_TTL_SECONDS = 3600


class ClaimLeadRequest(BaseModel):
    tenant_slug: str = Field(min_length=2, max_length=100)
    agent_name: str = Field(min_length=1, max_length=100)


class ReleaseLeadRequest(BaseModel):
    tenant_slug: str = Field(min_length=2, max_length=100)
    agent_name: str = Field(min_length=1, max_length=100)


class AgentMessageRequest(BaseModel):
    tenant_slug: str = Field(min_length=2, max_length=100)
    agent_name: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=4000)


def _lock_key(tenant_id: uuid.UUID, lead_id: uuid.UUID) -> str:
    return f"lock:lead:{tenant_id}:{lead_id}"


async def _get_tenant_and_lead(
    db: AsyncSession, tenant_slug: str, lead_id: uuid.UUID
) -> tuple[Tenant, Lead]:
    tenant = (await db.execute(select(Tenant).where(Tenant.slug == tenant_slug))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    lead = (
        await db.execute(select(Lead).where(Lead.id == lead_id, Lead.tenant_id == tenant.id))
    ).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

    return tenant, lead


def _get_redis(request: Request):
    redis_pool = getattr(request.app.state, "arq_pool", None)
    if redis_pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis connection is not available",
        )
    return redis_pool


@router.get("")
async def list_leads(tenant_slug: str, db: AsyncSession = Depends(get_db)):
    tenant = (await db.execute(select(Tenant).where(Tenant.slug == tenant_slug))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    leads = (
        await db.execute(
            select(Lead).where(Lead.tenant_id == tenant.id).order_by(Lead.updated_at.desc())
        )
    ).scalars().all()

    return [
        {
            "id": str(row.id),
            "prospect_name": row.prospect_name,
            "status": row.status,
            "urgency_score": row.urgency_score,
        }
        for row in leads
    ]


@router.post("/{lead_id}/claim")
async def claim_lead(
    lead_id: uuid.UUID,
    payload: ClaimLeadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    redis_pool = _get_redis(request)
    tenant, lead = await _get_tenant_and_lead(db, payload.tenant_slug, lead_id)
    key = _lock_key(tenant.id, lead.id)

    acquired = await redis_pool.set(key, payload.agent_name, ex=LOCK_TTL_SECONDS, nx=True)
    if not acquired:
        current_holder = await redis_pool.get(key)
        holder_name = (
            current_holder.decode()
            if isinstance(current_holder, bytes)
            else str(current_holder or "another agent")
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Lead is already claimed by {holder_name}",
        )

    lead.status = "claimed"
    db.add(
        Message(
            tenant_id=tenant.id,
            lead_id=lead.id,
            sender_type="system",
            channel=lead.source_channel,
            content=f"Conversation claimed by {payload.agent_name}",
        )
    )
    await db.commit()

    return {"status": "claimed", "lead_id": str(lead.id), "claimed_by": payload.agent_name}


@router.post("/{lead_id}/messages", status_code=status.HTTP_201_CREATED)
async def send_agent_message(
    lead_id: uuid.UUID,
    payload: AgentMessageRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    redis_pool = _get_redis(request)
    tenant, lead = await _get_tenant_and_lead(db, payload.tenant_slug, lead_id)
    key = _lock_key(tenant.id, lead.id)

    raw_holder = await redis_pool.get(key)
    holder = raw_holder.decode() if isinstance(raw_holder, bytes) else raw_holder
    if holder and holder != payload.agent_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Lead is locked by {holder}",
        )

    msg = Message(
        tenant_id=tenant.id,
        lead_id=lead.id,
        sender_type="agent",
        channel=lead.source_channel,
        content=payload.content,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)

    return {"status": "sent", "message_id": str(msg.id), "lead_id": str(lead.id)}


@router.get("/{lead_id}/messages")
async def get_lead_messages(
    lead_id: uuid.UUID,
    tenant_slug: str,
    db: AsyncSession = Depends(get_db),
):
    tenant, lead = await _get_tenant_and_lead(db, tenant_slug, lead_id)
    msgs = (
        await db.execute(
            select(Message)
            .where(Message.lead_id == lead.id, Message.tenant_id == tenant.id)
            .order_by(Message.created_at.asc())
        )
    ).scalars().all()

    return [
        {
            "id": str(m.id),
            "sender_type": m.sender_type,
            "channel": m.channel,
            "content": m.content,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in msgs
    ]


@router.post("/{lead_id}/release")
async def release_lead(
    lead_id: uuid.UUID,
    payload: ReleaseLeadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    redis_pool = _get_redis(request)
    tenant, lead = await _get_tenant_and_lead(db, payload.tenant_slug, lead_id)
    key = _lock_key(tenant.id, lead.id)

    raw_holder = await redis_pool.get(key)
    holder = raw_holder.decode() if isinstance(raw_holder, bytes) else raw_holder
    if holder and holder != payload.agent_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot release lead held by {holder}",
        )

    await redis_pool.delete(key)
    lead.status = "ai_active"
    db.add(
        Message(
            tenant_id=tenant.id,
            lead_id=lead.id,
            sender_type="system",
            channel=lead.source_channel,
            content=f"Conversation released by {payload.agent_name}; AI resumed",
        )
    )
    await db.commit()

    return {"status": "released", "lead_id": str(lead.id), "new_status": "ai_active"}