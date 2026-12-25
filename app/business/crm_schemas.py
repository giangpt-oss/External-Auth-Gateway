"""Closed Pydantic request schemas for internal CRM read endpoints."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.reporting.schemas import TelegramScope


class CrmSearchRequest(TelegramScope):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(default='', max_length=200)
    record_type: Literal['lead', 'opportunity', 'all'] = 'opportunity'
    scope: Literal['mine', 'team', 'accessible'] = 'mine'
    company_id: int | None = Field(default=None, gt=0)
    team_id: int | None = Field(default=None, gt=0)
    owner_id: int | None = Field(default=None, gt=0)
    partner_id: int | None = Field(default=None, gt=0)
    partner_query: str | None = Field(default=None, max_length=200)
    stage_id: int | None = Field(default=None, gt=0)
    stage_query: str | None = Field(default=None, max_length=120)
    active_mode: Literal['active', 'archived', 'all'] | None = None
    outcome: Literal['won', 'lost', 'pending', 'all'] = 'all'
    deadline_from: str | None = None
    deadline_to: str | None = None
    limit: int = Field(default=10, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=5000)

    @model_validator(mode='after')
    def _validate_filters(self):
        if self.deadline_from:
            date.fromisoformat(self.deadline_from)
        if self.deadline_to:
            date.fromisoformat(self.deadline_to)
        if self.deadline_from and self.deadline_to and self.deadline_from > self.deadline_to:
            raise ValueError('Khoảng ngày chốt dự kiến không hợp lệ (từ ngày lớn hơn đến ngày).')
        # Contradictory explicit filter pair: asking strictly for lost records with active_mode='active'
        # can miss archived lost records; leave resolution explicit.
        if self.outcome == 'lost' and self.active_mode == 'active':
            raise ValueError('Hồ sơ Mất thường được lưu trữ; không thể chỉ lọc active_mode=active.')
        if self.outcome == 'won' and self.active_mode == 'archived':
            raise ValueError('Cặp lọc không hợp lệ: outcome=won và active_mode=archived.')
        return self


class CrmDetailRequest(TelegramScope):
    model_config = ConfigDict(extra='forbid')
    lead_id: int = Field(gt=0)
    company_id: int | None = Field(default=None, gt=0)


class CrmOptionsRequest(TelegramScope):
    model_config = ConfigDict(extra='forbid')
    kind: Literal[
        'partners', 'contacts', 'teams', 'users',
        'stages', 'lost_reasons', 'activity_types', 'tags',
    ]
    query: str = Field(default='', max_length=200)
    company_id: int | None = Field(default=None, gt=0)
    lead_id: int | None = Field(default=None, gt=0)
    team_id: int | None = Field(default=None, gt=0)
    parent_partner_id: int | None = Field(default=None, gt=0)
    limit: int = Field(default=10, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=5000)


class CrmTimelineRequest(TelegramScope):
    model_config = ConfigDict(extra='forbid')
    lead_id: int = Field(gt=0)
    company_id: int | None = Field(default=None, gt=0)
    section: Literal['activities', 'chatter', 'all'] = 'all'
    limit: int = Field(default=10, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=5000)
