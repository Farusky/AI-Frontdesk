import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.db import get_db
from app.models import Lead, Message, Tenant

router = APIRouter(tags=["webhooks"])


class WidgetInboundPayload(BaseModel):
    tenant_slug: str = Field(min_length=2, max_length=100)
    external_message_id: str = Field(min_length=1, max_length=120)
    prospect_name: str | None = Field(default=None, max_length=120)
    prospect_email: str | None = Field(default=None, max_length=150)
    prospect_phone: str | None = Field(default=None, max_length=30)
    lead_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=4000)


class WidgetInboundResponse(BaseModel):
    status: str
    tenant_id: uuid.UUID
    lead_id: uuid.UUID
    message_id: uuid.UUID
    queued_for_ai: bool


async def _get_or_create_demo_tenant(db: AsyncSession, slug: str) -> Tenant | None:
    result = await db.execute(select(Tenant).where(Tenant.slug == slug))
    tenant = result.scalar_one_or_none()
    if tenant is not None:
        return tenant

    if slug == "demo-clinic":
        tenant = Tenant(
            name="Demo Clinic",
            slug="demo-clinic",
            ai_persona_prompt=(
                "You are a helpful, polite front-desk receptionist for Demo Clinic. "
                "Keep answers clear and concise, ask for preferred appointment time when booking, "
                "and escalate urgent medical issues to a human."
            ),
        )
        db.add(tenant)
        await db.commit()
        await db.refresh(tenant)
        return tenant

    return None


@router.post("/widget", response_model=WidgetInboundResponse, status_code=status.HTTP_202_ACCEPTED)
async def receive_widget_message(
    payload: WidgetInboundPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    tenant = await _get_or_create_demo_tenant(db, payload.tenant_slug)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")

    tenant_id = tenant.id

    lead: Lead | None = None
    if payload.lead_id is not None:
        result = await db.execute(
            select(Lead).where(Lead.id == payload.lead_id, Lead.tenant_id == tenant_id)
        )
        lead = result.scalar_one_or_none()

    if lead is None:
        lead = Lead(
            tenant_id=tenant_id,
            source_channel="web_widget",
            prospect_name=payload.prospect_name,
            prospect_email=payload.prospect_email,
            prospect_phone=payload.prospect_phone,
            status="ai_active",
        )
        db.add(lead)
        await db.flush()

    msg = Message(
        tenant_id=tenant_id,
        lead_id=lead.id,
        sender_type="prospect",
        channel="web_widget",
        external_message_id=payload.external_message_id,
        content=payload.message,
    )
    db.add(msg)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.execute(
            select(Message).where(
                Message.tenant_id == tenant_id,
                Message.external_message_id == payload.external_message_id,
            )
        )
        dup_msg = existing.scalar_one_or_none()
        if dup_msg:
            return WidgetInboundResponse(
                status="duplicate_ignored",
                tenant_id=tenant_id,
                lead_id=dup_msg.lead_id,
                message_id=dup_msg.id,
                queued_for_ai=False,
            )
        raise

    await db.refresh(msg)

    arq_pool = getattr(request.app.state, "arq_pool", None)
    queued = False
    if arq_pool is not None:
        await arq_pool.enqueue_job(
            "process_incoming_message",
            str(tenant_id),
            str(lead.id),
            str(msg.id),
        )
        queued = True

    return WidgetInboundResponse(
        status="accepted",
        tenant_id=tenant_id,
        lead_id=lead.id,
        message_id=msg.id,
        queued_for_ai=queued,
    )