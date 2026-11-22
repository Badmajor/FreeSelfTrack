from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

STORY_POINTS = {1, 2, 3, 5, 8, 13, 21}


def valid_story_points(value: object) -> object:
    if value is not None and (type(value) is not int or value not in STORY_POINTS):
        raise ValueError("Story points must be one of 1, 2, 3, 5, 8, 13, 21")
    return value


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)

    @field_validator("first_name", "last_name")
    @classmethod
    def names_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name must not be blank")
        return value


class RegistrationResponse(BaseModel):
    message: str = "Check your email to confirm your registration, then sign in."


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=1, max_length=1024)
    password: str = Field(max_length=128)


class VerificationResponse(BaseModel):
    message: str = "Confirmation processed. You can sign in with your account credentials."


class LoginRequest(BaseModel):
    email: str = Field(min_length=1)
    password: str = Field(min_length=1)


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    first_name: str
    last_name: str


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)

    @field_validator("first_name", "last_name")
    @classmethod
    def names_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name must not be blank")
        return value


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    is_system_admin: bool
    must_change_password: bool
    is_active: bool
    created_at: datetime
    profile: ProfileResponse


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


class OrganizationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Name must not be blank")
        return value.strip()


class OrganizationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str | None) -> str:
        if value is None or not value.strip():
            raise ValueError("Name must not be null or blank")
        return value.strip()


class MembershipPut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["member", "manager"]


class MemberUser(BaseModel):
    id: UUID
    first_name: str
    last_name: str
    is_active: bool


class MembershipResponse(BaseModel):
    user: MemberUser
    role: Literal["member", "manager"]
    state: Literal["active", "archived", "revoked"]


class MembershipPage(BaseModel):
    items: list[MembershipResponse]
    next_cursor: str | None = None


class OrganizationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    description: str | None = None
    archived_at: datetime | None = None

    capabilities: dict[str, bool] = Field(default_factory=dict)


class ConfirmRequest(BaseModel):
    confirm: bool


class ProjectCreate(OrganizationCreate):
    organization_id: UUID
    manager_ids: list[UUID] = Field(default_factory=list)

    @field_validator("manager_ids")
    @classmethod
    def unique_managers(cls, value: list[UUID]) -> list[UUID]:
        if len(value) != len(set(value)):
            raise ValueError("Manager IDs must be unique")
        return value


class ProjectUpdate(OrganizationUpdate):
    pass


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    organization_slug: str
    name: str
    slug: str
    description: str | None = None
    archived_at: datetime | None = None

    capabilities: dict[str, bool] = Field(default_factory=dict)


class StatusCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    position: int | None = Field(default=None, ge=0)
    is_active: bool = True
    is_completed: bool = False

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Status name must not be blank")
        return value


class StatusUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    position: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
    is_completed: bool | None = None

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Status name must not be blank")
        return value


class StatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    name: str
    position: int
    is_active: bool
    is_completed: bool


class StatusReorder(BaseModel):
    status_ids: list[UUID] = Field(min_length=1)


class UserSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str


class ParticipantSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    is_active: bool = True

    id: UUID
    first_name: str
    last_name: str


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str | None = None
    status_id: UUID
    reporter_id: UUID | None = None
    assignee_id: UUID | None = None
    story_points: int | None = None
    due_date: date | None = None
    priority: Literal["low", "normal", "major", "critical"] | None = None

    _story_points = field_validator("story_points", mode="before")(valid_story_points)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    status_id: UUID | None = None
    reporter_id: UUID | None = None
    assignee_id: UUID | None = None
    story_points: int | None = None
    due_date: date | None = None
    priority: Literal["low", "normal", "major", "critical"] | None = None

    _story_points = field_validator("story_points", mode="before")(valid_story_points)


class AssigneeSummary(ParticipantSummary):
    unavailable_reasons: list[str] = Field(default_factory=list)


class ParticipantPage(BaseModel):
    items: list[ParticipantSummary]
    next_cursor: str | None


class TaskResponse(BaseModel):
    archived_at: datetime | None = None
    model_config = ConfigDict(from_attributes=True)

    capabilities: dict[str, bool] = Field(default_factory=dict)

    id: UUID
    project_id: UUID
    status_id: UUID
    slug: str
    title: str
    description: str | None
    created_by: UUID
    reporter_id: UUID
    assignee_id: UUID | None
    reporter: ParticipantSummary
    assignee: AssigneeSummary | None
    story_points: int | None
    due_date: date | None
    priority: Literal["low", "normal", "major", "critical"] | None
    watchers: list[ParticipantSummary] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class TaskLinkCreate(BaseModel):
    target_task_id: UUID
    relation_type: Literal["blocks", "depends_on", "related"]


class TaskLinkTaskSummary(BaseModel):
    archived_at: datetime | None = None
    can_edit: bool = False
    id: UUID
    slug: str
    title: str
    project_id: UUID
    project_name: str
    status_id: UUID
    status_name: str


class TaskLinkResponse(BaseModel):
    can_delete: bool = False
    id: UUID
    relation_type: Literal["blocks", "depends_on", "related"]
    task: TaskLinkTaskSummary
    created_by: ParticipantSummary
    created_at: datetime


class TaskSearchResponse(BaseModel):
    items: list[TaskLinkTaskSummary]


class BoardColumnResponse(BaseModel):
    status: StatusResponse
    tasks: list[TaskResponse]
    next_cursor: str | None = None


class BoardResponse(BaseModel):
    project_id: UUID
    columns: list[BoardColumnResponse]


class TaskPageResponse(BaseModel):
    tasks: list[TaskResponse]
    next_cursor: str | None = None


class TaskHistoryPageResponse(BaseModel):
    entries: list["TaskHistoryResponse"]
    next_cursor: str | None = None


class TaskHistoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    changed_by: UUID
    actor: ProfileResponse
    from_status_id: UUID | None = None
    to_status_id: UUID | None = None
    event_type: str
    field_name: str | None = None
    old_value: str | None = None
    new_value: str | None = None
    created_at: datetime


class WatcherRequest(BaseModel):
    user_id: UUID | None = None


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    recipient_id: UUID
    task_id: UUID | None
    event_type: str
    message: str
    event_data: str | None
    created_at: datetime
    read_at: datetime | None


class UnreadCountResponse(BaseModel):
    count: int


class OrganizationPage(BaseModel):
    items: list[OrganizationResponse]
    next_cursor: str | None = None


class ProjectPage(BaseModel):
    items: list[ProjectResponse]
    next_cursor: str | None = None


class TaskListPage(BaseModel):
    items: list[TaskResponse]
    next_cursor: str | None = None
