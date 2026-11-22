import base64
import binascii
import json
import re
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.cursor import decode_cursor, encode_cursor
from app.models import (
    Organization,
    Project,
    ProjectStatus,
    ProjectTaskSequence,
    Task,
    TaskHistory,
    TaskLink,
    User,
    resource_slug,
)
from app.repositories.administration import AdministrationRepository
from app.repositories.archive import ArchiveRepository
from app.repositories.domain import DomainRepository
from app.repositories.memberships import MembershipRepository
from app.repositories.sessions import SessionRepository
from app.repositories.task_access import TaskAccessRepository
from app.schemas.administrative_audit import (
    AdministrativeAuditWrite,
    AuditChange,
    WorkflowStatusSnapshot,
)
from app.schemas.domain import (
    AssigneeSummary,
    BoardColumnResponse,
    BoardResponse,
    ConfirmRequest,
    NotificationResponse,
    OrganizationCreate,
    OrganizationPage,
    OrganizationResponse,
    OrganizationUpdate,
    ParticipantPage,
    ParticipantSummary,
    ProfileResponse,
    ProjectCreate,
    ProjectPage,
    ProjectResponse,
    ProjectUpdate,
    StatusCreate,
    StatusReorder,
    StatusResponse,
    StatusUpdate,
    TaskCreate,
    TaskHistoryPageResponse,
    TaskHistoryResponse,
    TaskLinkCreate,
    TaskLinkResponse,
    TaskLinkTaskSummary,
    TaskListPage,
    TaskPageResponse,
    TaskResponse,
    TaskSearchResponse,
    TaskUpdate,
    UnreadCountResponse,
    WatcherRequest,
)
from app.services.administration import AdministrationService
from app.services.administrative_audit import AdministrativeAuditService
from app.services.audit import record_event
from app.services.errors import (
    AdministrativeError,
    ConflictError,
    InvalidWorkflowError,
    NotFoundError,
    PermissionDeniedError,
)
from app.services.memberships import MembershipService
from app.services.sessions import SessionService

DEFAULT_STATUSES = ("Backlog", "In Progress", "Done")


def project_slug_prefix(name: str) -> str:
    words = re.findall(r"[^\W_]+", name, flags=re.UNICODE)
    if len(words) > 1:
        prefix = "".join(word[0] for word in words)
    elif words:
        prefix = words[0][:3]
    else:
        prefix = "TASK"
    return prefix.upper()[:40] or "TASK"


class DomainService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = DomainRepository(session)
        self.administration = AdministrationService(session)
        self.access = TaskAccessRepository(session)
        self.lifecycle_audit = AdministrativeAuditService(session)
        self._response_projects: dict[UUID, Project] = {}
        self._editable_scopes: dict[tuple[UUID, UUID], set[UUID]] = {}
        self._response_permissions: dict[tuple[UUID, UUID], tuple[bool, bool, bool]] = {}

    async def organization_responses(
        self, user_id: UUID, organizations: list[Organization]
    ) -> list[OrganizationResponse]:
        user = await self.repository.get_user(user_id)
        admin = bool(user and user.is_active and user.is_system_admin)
        org_roles, _ = await AdministrationRepository(self.session).active_memberships(user_id)
        responses = []
        for organization in organizations:
            active = organization.archived_at is None
            manager = admin or org_roles.get(organization.id) == "manager"
            result = OrganizationResponse.model_validate(organization)
            result.capabilities = {
                "edit": active and manager,
                "manage_members": active and manager,
                "manage_managers": active and admin,
                "archive": active and admin,
                "restore": not active and admin,
                "create_project": active and manager,
                "create_user": active and manager,
                "view_audit": True,
            }
            responses.append(result)
        return responses

    async def organization_response(
        self, user_id: UUID, organization: Organization
    ) -> OrganizationResponse:
        return (await self.organization_responses(user_id, [organization]))[0]

    async def project_responses(
        self, user_id: UUID, projects: list[Project]
    ) -> list[ProjectResponse]:
        user = await self.repository.get_user(user_id)
        admin = bool(user and user.is_active and user.is_system_admin)
        org_roles, project_roles = await AdministrationRepository(self.session).active_memberships(
            user_id
        )
        responses = []
        parents = await self.repository.organizations_by_ids(
            {project.organization_id for project in projects}
        )
        for project in projects:
            parent = parents.get(project.organization_id)
            parent_active = parent is not None and parent.archived_at is None
            active = project.archived_at is None and parent_active
            parent_manager = admin or org_roles.get(project.organization_id) == "manager"
            manager = parent_manager or project_roles.get(project.id) == "manager"
            result = ProjectResponse(
                id=project.id,
                organization_id=project.organization_id,
                organization_slug=parent.slug if parent is not None else "",
                name=project.name,
                slug=project.slug,
                description=project.description,
                archived_at=project.archived_at,
            )
            result.capabilities = {
                "edit": active and manager,
                "manage_members": active and manager,
                "manage_managers": active and parent_manager,
                "archive": active and parent_manager,
                "restore": project.archived_at is not None and parent_active and parent_manager,
                "manage_workflow": active and manager,
                "create_task": active and (parent_manager or project.id in project_roles),
                "view_audit": True,
            }
            responses.append(result)
        return responses

    async def project_response(self, user_id: UUID, project: Project) -> ProjectResponse:
        return (await self.project_responses(user_id, [project]))[0]

    async def editable_projects(self, user_id: UUID, organization_id: UUID) -> set[UUID]:
        key = (user_id, organization_id)
        if key not in self._editable_scopes:
            self._editable_scopes[key] = await self.access.editable_projects(
                user_id, organization_id
            )
        return self._editable_scopes[key]

    async def can_archive_task(self, user_id: UUID, task: Task) -> bool:
        project = await self.repository.get_project(task.project_id)
        if project is None or not await self.repository.has_project_access(project.id, user_id):
            return False
        return await self.administration.can_manage(
            user_id, project.organization_id, project.id
        ) or user_id in {task.created_by, task.reporter_id, task.assignee_id}

    async def task_capabilities(self, user_id: UUID, task: Task) -> dict[str, bool]:
        key = (user_id, task.project_id)
        if key not in self._response_permissions:
            edit = await self.repository.has_project_access(task.project_id, user_id)
            project = await self.repository.get_project(task.project_id)
            assert project is not None
            self._response_projects[task.project_id] = project
            manager = await self.administration.can_manage(
                user_id, project.organization_id, project.id
            )
            comment = await self.access.can_read_project(user_id, task.project_id)
            self._response_permissions[key] = edit, manager, comment
        edit, manager, comment = self._response_permissions[key]
        project = self._response_projects[task.project_id]
        active = task.archived_at is None and project.archived_at is None
        lifecycle = edit and (
            manager or user_id in {task.created_by, task.reporter_id, task.assignee_id}
        )
        return {
            "link": active and bool(await self.editable_projects(user_id, project.organization_id)),
            "edit": active and edit,
            "comment": active and comment,
            "manage_watchers": active and edit and (manager or user_id == task.assignee_id),
            "watch": active and edit,
            "archive": active and lifecycle,
            "restore": task.archived_at is not None and lifecycle,
            "view_audit": True,
        }

    async def participants(
        self, user_id: UUID, task_id: UUID, kind: str, query: str, cursor: str | None, limit: int
    ) -> ParticipantPage:
        task = await self.get_task(user_id, task_id)
        prefix = [str(task_id), kind, query]
        after = None
        if cursor:
            try:
                payload = json.loads(base64.urlsafe_b64decode(cursor))
                if not isinstance(payload, list) or len(payload) != 4 or payload[:3] != prefix:
                    raise ValueError
                after = UUID(payload[3])
            except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
                raise AdministrativeError(422, "invalid_cursor", "Invalid cursor") from exc
        rows = await self.access.candidates(task.project_id, kind, query, after, limit)
        items = [self._participant_summary(user) for user in rows[:limit]]
        next_cursor = (
            base64.urlsafe_b64encode(json.dumps([*prefix, str(items[-1].id)]).encode()).decode()
            if len(rows) > limit
            else None
        )
        return ParticipantPage(items=items, next_cursor=next_cursor)

    async def _workflow_snapshot(self, project_id: UUID) -> tuple[WorkflowStatusSnapshot, ...]:
        statuses = await self.repository.list_statuses(project_id)
        statuses += await self.repository.list_archived_statuses(project_id)
        return tuple(
            WorkflowStatusSnapshot(
                id=item.id,
                name=item.name,
                position=item.position,
                is_active=item.is_active,
                is_completed=item.is_completed,
            )
            for item in sorted(statuses, key=lambda item: item.id)
        )

    async def _audit_workflow(
        self, actor_id: UUID, project_id: UUID, before: tuple[WorkflowStatusSnapshot, ...]
    ) -> None:
        await self.session.flush()
        after = await self._workflow_snapshot(project_id)
        old_by_id = {item.id: item for item in before}
        new_by_id = {item.id: item for item in after}
        changed = {
            key
            for key in old_by_id.keys() | new_by_id.keys()
            if old_by_id.get(key) != new_by_id.get(key)
        }
        AdministrativeAuditService(self.session).record(
            AdministrativeAuditWrite(
                actor_id=actor_id,
                entity_type="project",
                entity_id=project_id,
                action="workflow_changed",
                changes=(
                    AuditChange(
                        field="statuses",
                        old=tuple(item for item in before if item.id in changed),
                        new=tuple(item for item in after if item.id in changed),
                    ),
                ),
            )
        )

    def _audit_lifecycle(
        self,
        actor_id: UUID,
        scope: Literal["organization", "project", "task"],
        scope_id: UUID,
        old: datetime | None,
        new: datetime | None,
        organization_id: UUID | None = None,
    ) -> None:
        if old is not None and old.tzinfo is None:
            old = old.replace(tzinfo=UTC)
        self.lifecycle_audit.record(
            AdministrativeAuditWrite(
                actor_id=actor_id,
                entity_type=scope,
                entity_id=scope_id,
                action="archived" if new is not None else "restored",
                changes=(AuditChange(field="archived_at", old=old, new=new),),
            )
        )

        if scope != "task" and old != new:
            record_event(
                self.session,
                "resource_deleted" if new is not None else "resource_restored",
                actor_id=actor_id,
                target_type=scope,
                target_id=scope_id,
                organization_id=scope_id if scope == "organization" else organization_id,
            )

    async def _require_project_participant(self, project_id: UUID, member_id: UUID) -> None:
        member = await self.repository.get_project_member(project_id, member_id)
        if member is None or member.state != "active":
            raise InvalidWorkflowError(
                "User must be an active project member; add them to the project first"
            )

    async def create_organization(self, user_id: UUID, data: OrganizationCreate) -> Organization:
        await MembershipService(self.session).lock(user_id)
        if not await self.administration.can_manage(user_id):
            raise AdministrativeError(403, "permission_denied", "System administrator required")
        organization_id = uuid4()
        organization = Organization(
            id=organization_id,
            name=data.name,
            slug=resource_slug(data.name, organization_id),
            description=data.description,
        )
        self.session.add(organization)
        await self.session.flush()
        AdministrativeAuditService(self.session).record(
            AdministrativeAuditWrite(
                actor_id=user_id,
                entity_type="organization",
                entity_id=organization.id,
                action="created",
                changes=(
                    AuditChange(field="name", old=None, new=organization.name),
                    AuditChange(field="description", old=None, new=organization.description),
                ),
            )
        )
        await self.session.commit()
        return organization

    async def resource_page(
        self,
        user_id: UUID,
        scope: str,
        parent_id: UUID | None,
        state: str,
        cursor: str | None,
        limit: int,
    ) -> OrganizationPage | ProjectPage | TaskListPage:
        if scope == "project":
            assert parent_id is not None
            await self.get_organization(user_id, parent_id)
        if scope == "task":
            assert parent_id is not None
            await self.get_project_for_read(user_id, parent_id)
        prefix = [scope, str(parent_id), state]
        after = None
        if cursor:
            try:
                values = json.loads(base64.urlsafe_b64decode(cursor))
                if not isinstance(values, list) or len(values) != 4 or values[:3] != prefix:
                    raise ValueError
                after = UUID(values[3])
            except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
                raise AdministrativeError(422, "invalid_cursor", "Invalid cursor") from exc
        rows = await ArchiveRepository(self.session).page(
            scope, user_id, parent_id, state, after, limit
        )
        next_cursor = (
            base64.urlsafe_b64encode(
                json.dumps([*prefix, str(rows[limit - 1].id)]).encode()
            ).decode()
            if len(rows) > limit
            else None
        )
        rows = rows[:limit]
        if scope == "organization":
            return OrganizationPage(
                items=await self.organization_responses(
                    user_id, [row for row in rows if isinstance(row, Organization)]
                ),
                next_cursor=next_cursor,
            )
        if scope == "project":
            return ProjectPage(
                items=await self.project_responses(
                    user_id, [row for row in rows if isinstance(row, Project)]
                ),
                next_cursor=next_cursor,
            )
        reasons = await self._assignee_reasons([row.id for row in rows])
        return TaskListPage(
            items=[
                await self._task_response(row, reasons, user_id=user_id)
                for row in rows
                if isinstance(row, Task)
            ],
            next_cursor=next_cursor,
        )

    async def list_organizations(self, user_id: UUID) -> list[Organization]:
        return await self.repository.list_organizations_for_user(user_id)

    async def get_organization(self, user_id: UUID, organization_id: UUID) -> Organization:
        organization = await self.repository.get_organization(organization_id)
        if organization is None:
            raise NotFoundError("Organization not found")
        if not await self.repository.has_organization_access(organization_id, user_id):
            raise NotFoundError("Organization not found")
        return organization

    async def list_projects(self, user_id: UUID, organization_id: UUID) -> list[Project]:
        await self.get_organization(user_id, organization_id)
        return await self.repository.list_projects_for_user(organization_id, user_id)

    async def create_project(self, user_id: UUID, data: ProjectCreate) -> Project:
        memberships = MembershipService(self.session)
        await memberships.lock(user_id)
        await memberships.resource(user_id, "organization", data.organization_id, mutate=True)
        project_id = uuid4()
        project = Project(
            id=project_id,
            organization_id=data.organization_id,
            name=data.name,
            slug=resource_slug(data.name, project_id),
            description=data.description,
        )
        self.session.add(project)
        await self.session.flush()
        self.session.add(ProjectTaskSequence(project_id=project.id, next_number=1))
        for position, name in enumerate(DEFAULT_STATUSES):
            self.session.add(
                ProjectStatus(
                    project_id=project.id,
                    name=name,
                    position=position,
                    is_completed=name == "Done",
                )
            )
        memberships.audit_writer.record(
            AdministrativeAuditWrite(
                actor_id=user_id,
                entity_type="project",
                entity_id=project.id,
                action="created",
                changes=(
                    AuditChange(field="name", old=None, new=project.name),
                    AuditChange(field="description", old=None, new=project.description),
                ),
            )
        )
        for manager_id in data.manager_ids:
            await memberships.apply(user_id, "project", project.id, manager_id, "manager")
        await self.session.commit()
        return project

    async def get_project(self, user_id: UUID, project_id: UUID) -> Project:
        project = await self.get_project_for_read(user_id, project_id)
        organization = await self.repository.get_organization(project.organization_id)
        assert organization is not None
        if organization.archived_at is not None:
            raise AdministrativeError(409, "parent_archived", "Restore the organization first")
        if project.archived_at is not None:
            raise AdministrativeError(409, "object_archived", "Restore the project first")
        if not await self.repository.has_project_access(project_id, user_id):
            raise PermissionDeniedError("Project access required")
        return project

    async def get_project_for_read(self, user_id: UUID, project_id: UUID) -> Project:
        project = await self.repository.get_project(project_id)
        if project is None or not await self.access.can_read_project(user_id, project_id):
            raise NotFoundError("Project not found")
        return project

    async def update_organization(
        self, user_id: UUID, organization_id: UUID, data: OrganizationUpdate
    ) -> Organization:
        memberships = MembershipService(self.session)
        await memberships.lock(user_id)
        organization = await memberships.resource(
            user_id, "organization", organization_id, mutate=True
        )
        assert isinstance(organization, Organization)
        self._update_resource(user_id, organization, data)
        await self.session.commit()
        return organization

    async def update_project(self, user_id: UUID, project_id: UUID, data: ProjectUpdate) -> Project:
        memberships = MembershipService(self.session)
        await memberships.lock(user_id)
        project = await memberships.resource(user_id, "project", project_id, mutate=True)
        assert isinstance(project, Project)
        self._update_resource(user_id, project, data)
        await self.session.commit()
        return project

    def _update_resource(
        self, user_id: UUID, resource: Organization | Project, data: OrganizationUpdate
    ) -> None:
        changes = []
        for field in ("name", "description"):
            if field in data.model_fields_set:
                value = getattr(data, field)
                changes.append(AuditChange(field=field, old=getattr(resource, field), new=value))
                setattr(resource, field, value)
        if changes:
            AdministrativeAuditService(self.session).record(
                AdministrativeAuditWrite(
                    actor_id=user_id,
                    entity_type="project" if isinstance(resource, Project) else "organization",
                    entity_id=resource.id,
                    action="updated",
                    changes=tuple(changes),
                )
            )

    async def archive_organization(
        self, user_id: UUID, organization_id: UUID, data: ConfirmRequest
    ) -> Organization:
        return await self.organization_lifecycle(user_id, organization_id, restore=False, data=data)

    async def restore_organization(self, user_id: UUID, organization_id: UUID) -> Organization:
        return await self.organization_lifecycle(user_id, organization_id, restore=True)

    async def organization_lifecycle(
        self,
        user_id: UUID,
        organization_id: UUID,
        *,
        restore: bool,
        data: ConfirmRequest | None = None,
    ) -> Organization:
        self.lifecycle_audit = AdministrativeAuditService(self.session)
        await self._lock_active_user(user_id)
        organization = await self.get_organization(user_id, organization_id)
        await self.administration.require_manager(user_id)
        if data is not None:
            self._require_confirmation(data)
        if (organization.archived_at is None) == restore:
            return organization
        repository = ArchiveRepository(self.session)
        projects = await repository.projects(organization_id)
        project_ids = [project.id for project in projects]
        timestamp = None if restore else datetime.now(UTC)
        self._audit_lifecycle(
            user_id, "organization", organization.id, organization.archived_at, timestamp
        )
        organization.archived_at = timestamp
        if not restore:
            for project in projects:
                if project.archived_at is None:
                    self._audit_lifecycle(
                        user_id, "project", project.id, None, timestamp, organization_id
                    )
                    project.archived_at = timestamp
            for task in await repository.tasks(project_ids):
                self._audit_lifecycle(user_id, "task", task.id, None, timestamp)
                flag_modified(task, "updated_at")
                task.archived_at = timestamp
        await repository.memberships(organization_id, project_ids, restore=restore)
        await self.session.commit()
        return organization

    async def archive_project(
        self, user_id: UUID, project_id: UUID, data: ConfirmRequest
    ) -> Project:
        return await self.project_lifecycle(user_id, project_id, restore=False, data=data)

    async def restore_project(self, user_id: UUID, project_id: UUID) -> Project:
        return await self.project_lifecycle(user_id, project_id, restore=True)

    async def project_lifecycle(
        self, user_id: UUID, project_id: UUID, *, restore: bool, data: ConfirmRequest | None = None
    ) -> Project:
        self.lifecycle_audit = AdministrativeAuditService(self.session)
        await self._lock_active_user(user_id)
        project = await self.get_project_for_read(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id)
        organization = await self.repository.get_organization(project.organization_id)
        assert organization is not None
        if organization.archived_at is not None:
            raise AdministrativeError(409, "parent_archived", "Restore the organization first")
        if data is not None:
            self._require_confirmation(data)
        if (project.archived_at is None) == restore:
            return project
        repository = ArchiveRepository(self.session)
        timestamp = None if restore else datetime.now(UTC)
        self._audit_lifecycle(
            user_id, "project", project.id, project.archived_at, timestamp, project.organization_id
        )
        project.archived_at = timestamp
        if not restore:
            for task in await repository.tasks([project_id]):
                self._audit_lifecycle(user_id, "task", task.id, None, timestamp)
                flag_modified(task, "updated_at")
                task.archived_at = timestamp
        await repository.memberships(None, [project_id], restore=restore)
        await self.session.commit()
        return project

    async def task_lifecycle(
        self, user_id: UUID, task_id: UUID, *, restore: bool, data: ConfirmRequest | None = None
    ) -> TaskResponse:
        self.lifecycle_audit = AdministrativeAuditService(self.session)
        await self._lock_active_user(user_id)
        task = await self.get_task(user_id, task_id)
        project = await self.repository.get_project(task.project_id)
        assert project is not None
        # Administrative scope is independent of the archived parent state.
        manager = await self.administration.can_manage(user_id, project.organization_id, project.id)
        if not manager and not await self.can_archive_task(user_id, task):
            raise PermissionDeniedError("Task lifecycle permission required")
        await self.require_active_parents(task)
        if data is not None:
            self._require_confirmation(data)
        if (task.archived_at is None) != restore:
            timestamp = None if restore else datetime.now(UTC)
            self._audit_lifecycle(user_id, "task", task.id, task.archived_at, timestamp)
            flag_modified(task, "updated_at")
            task.archived_at = timestamp
            await self.session.commit()
        return await self._task_response(task, user_id=user_id)

    async def require_active_parents(self, task: Task) -> None:
        project = await self.repository.get_project(task.project_id)
        assert project is not None
        organization = await self.repository.get_organization(project.organization_id)
        assert organization is not None
        if project.archived_at is not None or organization.archived_at is not None:
            raise AdministrativeError(409, "parent_archived", "Restore the parents first")

    async def require_active_task(self, task: Task) -> None:
        await self.require_active_parents(task)
        if task.archived_at is not None:
            raise AdministrativeError(409, "object_archived", "Restore the task first")

    async def create_status(
        self, user_id: UUID, project_id: UUID, data: StatusCreate
    ) -> ProjectStatus:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id, project.id)
        before = await self._workflow_snapshot(project_id)
        statuses = await self.repository.list_statuses(project_id)
        position = len(statuses) if data.position is None else min(data.position, len(statuses))
        if not data.is_active:
            archived_statuses = await self.repository.list_archived_statuses(project_id)
            position = -(len(archived_statuses) + 1000)
        project_status = ProjectStatus(
            project_id=project_id,
            name=data.name,
            position=position,
            is_active=data.is_active,
            is_completed=data.is_completed,
        )
        self.session.add(project_status)
        statuses.insert(position, project_status)
        await self._renumber(statuses)
        await self._audit_workflow(user_id, project_id, before)
        await self.session.commit()
        return project_status

    async def list_statuses(self, user_id: UUID, project_id: UUID) -> list[ProjectStatus]:
        await self.get_project_for_read(user_id, project_id)
        return await self.repository.list_statuses(project_id)

    async def list_archived_statuses(self, user_id: UUID, project_id: UUID) -> list[ProjectStatus]:
        await self.get_project_for_read(user_id, project_id)
        return await self.repository.list_archived_statuses(project_id)

    async def update_status(
        self, user_id: UUID, project_id: UUID, status_id: UUID, data: StatusUpdate
    ) -> ProjectStatus:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id, project.id)
        before = await self._workflow_snapshot(project_id)
        project_status = await self._get_project_status(project_id, status_id)
        if data.is_active is False:
            return await self.archive_status(user_id, project_id, status_id)
        if data.is_active is True and not project_status.is_active:
            return await self.restore_status(user_id, project_id, status_id)
        if data.name is not None:
            project_status.name = data.name
        if data.is_completed is not None:
            if project_status.is_completed and not data.is_completed:
                statuses = await self.repository.list_statuses(project_id)
                if sum(status.is_completed for status in statuses) <= 1:
                    raise ConflictError("At least one active completing status must remain")
            project_status.is_completed = data.is_completed
        if data.position is not None and data.position != project_status.position:
            statuses = await self.repository.list_statuses(project_id)
            statuses.remove(project_status)
            statuses.insert(min(data.position, len(statuses)), project_status)
            await self._renumber(statuses)
        await self._audit_workflow(user_id, project_id, before)
        await self.session.commit()
        return project_status

    async def reorder_statuses(
        self, user_id: UUID, project_id: UUID, data: StatusReorder
    ) -> list[ProjectStatus]:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id, project.id)
        before = await self._workflow_snapshot(project_id)
        statuses = await self.repository.list_statuses(project_id)
        current_ids = {project_status.id for project_status in statuses}
        if len(data.status_ids) != len(set(data.status_ids)) or set(data.status_ids) != current_ids:
            raise InvalidWorkflowError(
                "status_ids must contain every active project status exactly once"
            )
        by_id = {project_status.id: project_status for project_status in statuses}
        ordered = [by_id[status_id] for status_id in data.status_ids]
        await self._renumber(ordered)
        await self._audit_workflow(user_id, project_id, before)
        await self.session.commit()
        return ordered

    async def archive_status(
        self, user_id: UUID, project_id: UUID, status_id: UUID
    ) -> ProjectStatus:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id, project.id)
        before = await self._workflow_snapshot(project_id)
        project_status = await self._get_project_status(project_id, status_id)
        if not project_status.is_active:
            return project_status
        if await self.repository.has_tasks_for_status(status_id):
            raise ConflictError("Move all tasks before archiving this status")
        if len(await self.repository.list_statuses(project_id)) <= 1:
            raise ConflictError("At least one active status must remain")
        if project_status.is_completed:
            statuses = await self.repository.list_statuses(project_id)
            if sum(status.is_completed for status in statuses) <= 1:
                raise ConflictError("At least one active completing status must remain")
        project_status.is_active = False
        archived_statuses = await self.repository.list_archived_statuses(project_id)
        project_status.position = -(len(archived_statuses) + 1000)
        await self.session.flush()
        active_statuses = await self.repository.list_statuses(project_id)
        await self._renumber(active_statuses)
        await self._audit_workflow(user_id, project_id, before)
        await self.session.commit()
        return project_status

    async def restore_status(
        self, user_id: UUID, project_id: UUID, status_id: UUID
    ) -> ProjectStatus:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        await self.administration.require_manager(user_id, project.organization_id, project.id)
        before = await self._workflow_snapshot(project_id)
        project_status = await self._get_project_status(project_id, status_id)
        if project_status.is_active:
            return project_status
        project_status.is_active = True
        active_statuses = await self.repository.list_statuses(project_id)
        project_status.position = len(active_statuses)
        active_statuses.append(project_status)
        await self._renumber(active_statuses)
        await self._audit_workflow(user_id, project_id, before)
        await self.session.commit()
        return project_status

    async def create_task(self, user_id: UUID, project_id: UUID, data: TaskCreate) -> Task:
        await self._lock_active_user(user_id, shared=True)
        project = await self.get_project(user_id, project_id)
        project_status = await self.repository.get_status(data.status_id)
        if (
            project_status is None
            or project_status.project_id != project_id
            or not project_status.is_active
        ):
            raise InvalidWorkflowError("Task status must be an active status of the task project")
        reporter_id = data.reporter_id or user_id
        sequence = await self.repository.get_project_task_sequence(project_id)
        if sequence is None:
            raise ConflictError("Project task sequence is not initialized")
        sequence_number = sequence.next_number
        sequence.next_number += 1
        slug = f"{project_slug_prefix(project.name)}-{sequence_number}"
        await self._require_organization_user(project.organization_id, reporter_id)
        await self._require_project_participant(project_id, reporter_id)
        if data.assignee_id is not None:
            await self._require_organization_user(project.organization_id, data.assignee_id)
            await self._require_project_participant(project_id, data.assignee_id)
        task = Task(
            project_id=project_id,
            status_id=project_status.id,
            title=data.title,
            description=data.description,
            slug=slug,
            sequence_number=sequence_number,
            created_by=user_id,
            reporter_id=reporter_id,
            assignee_id=data.assignee_id,
            story_points=data.story_points,
            due_date=data.due_date,
            priority=data.priority,
        )
        self.session.add(task)
        await self.session.flush()
        if data.priority is not None:
            await self._record_history(
                task,
                user_id,
                "priority_changed",
                "priority",
                None,
                data.priority,
            )
        if data.story_points is not None:
            await self._record_history(
                task,
                user_id,
                "story_points_changed",
                "story_points",
                None,
                str(data.story_points),
            )
        if data.due_date is not None:
            await self._record_history(
                task,
                user_id,
                "due_date_changed",
                "due_date",
                None,
                data.due_date.isoformat(),
            )
            await self._queue_deadline_change_notifications(task, user_id)
        await self.session.commit()
        return task

    async def create_task_response(
        self, user_id: UUID, project_id: UUID, data: TaskCreate
    ) -> TaskResponse:
        task = await self.create_task(user_id, project_id, data)
        return await self._task_response(task, user_id=user_id)

    async def get_task(self, user_id: UUID, task_id: UUID) -> Task:
        task = await self.repository.get_task(task_id)
        if task is None:
            raise NotFoundError("Task not found")
        if not await self.access.can_read_task(user_id, task_id):
            raise NotFoundError("Task not found")
        return task

    async def get_task_response(self, user_id: UUID, task_id: UUID) -> TaskResponse:
        return await self._task_response(await self.get_task(user_id, task_id), user_id=user_id)

    async def resolve_compact_task_reference(
        self, user_id: UUID, task_reference: str, task_slug: str
    ) -> TaskResponse:
        try:
            if len(task_reference) != 22:
                raise ValueError
            raw_id = base64.urlsafe_b64decode(task_reference + "==")
            canonical = base64.urlsafe_b64encode(raw_id).decode().rstrip("=")
            if len(raw_id) != 16 or canonical != task_reference:
                raise ValueError
            task_id = UUID(bytes=raw_id)
        except (ValueError, binascii.Error) as exc:
            raise NotFoundError("Task not found") from exc
        task = await self.get_task(user_id, task_id)
        if task.slug != task_slug:
            raise NotFoundError("Task not found")
        return await self._task_response(task, user_id=user_id)

    async def update_task(self, user_id: UUID, task_id: UUID, data: TaskUpdate) -> Task:
        await self._lock_active_user(user_id, shared=True)
        task = await self.get_task(user_id, task_id)
        await self.require_active_task(task)
        if not await self.repository.has_project_access(task.project_id, user_id):
            raise PermissionDeniedError("Project membership is required to update tasks")
        project = await self.repository.get_project(task.project_id)
        if project is None:
            raise NotFoundError("Task not found")
        events: list[tuple[str, str, dict[str, str]]] = []
        if data.title is not None and data.title != task.title:
            old_title = task.title
            task.title = data.title
            await self._record_history(
                task, user_id, "title_changed", "title", old_title, data.title
            )
            events.append(("title_changed", "Task title changed", {"title": data.title}))
        if "description" in data.model_fields_set and data.description != task.description:
            old_description = task.description
            task.description = data.description
            await self._record_history(
                task,
                user_id,
                "description_changed",
                "description",
                old_description,
                data.description,
            )
            events.append(("description_changed", "Task description changed", {}))
        if data.status_id is not None and data.status_id != task.status_id:
            project_status = await self.repository.get_status(data.status_id)
            if (
                project_status is None
                or project_status.project_id != task.project_id
                or not project_status.is_active
            ):
                raise InvalidWorkflowError(
                    "Task status must be an active status of the task project"
                )
            old_status = await self.repository.get_status(task.status_id)
            self.session.add(
                TaskHistory(
                    task_id=task.id,
                    changed_by=user_id,
                    from_status_id=task.status_id,
                    to_status_id=project_status.id,
                    event_type="status_changed",
                    field_name="status",
                    old_value=old_status.name if old_status else None,
                    new_value=project_status.name,
                )
            )
            task.status_id = project_status.id
            events.append(
                ("status_changed", "Task status changed", {"status_id": str(project_status.id)})
            )
        if "reporter_id" in data.model_fields_set:
            if data.reporter_id is None:
                raise InvalidWorkflowError("A task must have a reporter")
            if data.reporter_id != task.reporter_id:
                await self._require_organization_user(project.organization_id, data.reporter_id)
                await self._require_project_participant(task.project_id, data.reporter_id)
                old_reporter = await self._display_name(task.reporter_id)
                new_reporter = await self._display_name(data.reporter_id)
                task.reporter_id = data.reporter_id
                await self._record_history(
                    task, user_id, "reporter_changed", "reporter", old_reporter, new_reporter
                )
                events.append(
                    (
                        "reporter_changed",
                        "Task reporter changed",
                        {"reporter_id": str(data.reporter_id)},
                    )
                )
        if "assignee_id" in data.model_fields_set:
            if data.assignee_id != task.assignee_id:
                if data.assignee_id is not None:
                    await self._require_organization_user(project.organization_id, data.assignee_id)
                    await self._require_project_participant(task.project_id, data.assignee_id)
                old_assignee = (
                    await self._display_name(task.assignee_id) if task.assignee_id else None
                )
                new_assignee = (
                    await self._display_name(data.assignee_id) if data.assignee_id else None
                )
                task.assignee_id = data.assignee_id
                await self._record_history(
                    task, user_id, "assignee_changed", "assignee", old_assignee, new_assignee
                )
                events.append(
                    (
                        "assignee_changed",
                        "Task assignee changed",
                        {"assignee_id": str(data.assignee_id) if data.assignee_id else ""},
                    )
                )
        if "story_points" in data.model_fields_set and data.story_points != task.story_points:
            old_points = str(task.story_points) if task.story_points is not None else None
            new_points = str(data.story_points) if data.story_points is not None else None
            task.story_points = data.story_points
            await self._record_history(
                task, user_id, "story_points_changed", "story_points", old_points, new_points
            )
        if "priority" in data.model_fields_set and data.priority != task.priority:
            old_priority = task.priority
            task.priority = data.priority
            await self._record_history(
                task,
                user_id,
                "priority_changed",
                "priority",
                old_priority,
                data.priority,
            )
        deadline_changed = "due_date" in data.model_fields_set and data.due_date != task.due_date
        if deadline_changed:
            old_deadline = task.due_date.isoformat() if task.due_date is not None else None
            new_deadline = data.due_date.isoformat() if data.due_date is not None else None
            task.due_date = data.due_date
            await self._record_history(
                task, user_id, "due_date_changed", "due_date", old_deadline, new_deadline
            )
        await self._queue_notifications(task, user_id, events)
        if deadline_changed:
            await self._queue_deadline_change_notifications(task, user_id)
        await self.session.commit()
        return task

    async def update_task_response(
        self, user_id: UUID, task_id: UUID, data: TaskUpdate
    ) -> TaskResponse:
        return await self._task_response(
            await self.update_task(user_id, task_id, data), user_id=user_id
        )

    async def search_organization_tasks(
        self, user_id: UUID, organization_id: UUID, slug: str, limit: int, state: str = "active"
    ) -> TaskSearchResponse:
        await self.get_organization(user_id, organization_id)
        normalized = slug.strip()
        if not normalized:
            raise InvalidWorkflowError("Task slug is required")
        rows = await self.repository.search_organization_tasks(
            organization_id, normalized, limit, user_id, state
        )
        return TaskSearchResponse(
            items=[
                self._task_link_summary(
                    task,
                    project,
                    status,
                    can_edit=project.id in await self.editable_projects(user_id, organization_id),
                )
                for task, project, status in rows
            ]
        )

    async def list_task_links(self, user_id: UUID, task_id: UUID) -> list[TaskLinkResponse]:
        task = await self.get_task(user_id, task_id)
        responses: list[TaskLinkResponse] = []
        for link in await self.repository.list_task_links(task_id, user_id):
            responses.append(await self._task_link_response(task, link, user_id))
        return responses

    async def create_task_link(
        self, user_id: UUID, task_id: UUID, data: TaskLinkCreate
    ) -> tuple[TaskLinkResponse, bool]:
        await self._lock_active_user(user_id, shared=True)
        source = await self.get_task(user_id, task_id)
        target = await self.get_task(user_id, data.target_task_id)
        await self.require_active_task(source)
        await self.require_active_task(target)
        if target is None:
            raise NotFoundError("Task not found")
        source_project = await self.repository.get_project(source.project_id)
        target_project = await self.repository.get_project(target.project_id)
        if (
            source_project is None
            or target_project is None
            or target_project.archived_at is not None
            or source_project.organization_id != target_project.organization_id
        ):
            raise NotFoundError("Task not found")
        if source.id == target.id:
            raise InvalidWorkflowError("A task cannot link to itself")
        await self.get_organization(user_id, source_project.organization_id)
        if not (
            await self.repository.has_project_access(source.project_id, user_id)
            or await self.repository.has_project_access(target.project_id, user_id)
        ):
            raise PermissionDeniedError("Project membership is required to manage links")
        task_a_id, task_b_id = sorted((source.id, target.id), key=lambda value: value.int)
        relation_type = "related" if data.relation_type == "related" else "blocks"
        blocking_task_id = None
        if data.relation_type == "blocks":
            blocking_task_id = source.id
        elif data.relation_type == "depends_on":
            blocking_task_id = target.id
        # Lock in canonical order so concurrent requests for the same pair serialize.
        await self.repository.lock_task_pair(task_a_id, task_b_id)
        existing = await self.repository.get_task_link_pair(task_a_id, task_b_id)
        if existing is not None:
            if (
                existing.relation_type == relation_type
                and existing.blocking_task_id == blocking_task_id
            ):
                return await self._task_link_response(source, existing, user_id), False
            raise ConflictError("Tasks are already linked with another relation")
        link = TaskLink(
            task_a_id=task_a_id,
            task_b_id=task_b_id,
            relation_type=relation_type,
            blocking_task_id=blocking_task_id,
            created_by=user_id,
        )
        self.session.add(link)
        try:
            await self.session.flush()
        except IntegrityError as error:
            await self.session.rollback()
            existing = await self.repository.get_task_link_pair(task_a_id, task_b_id)
            if existing is None:
                raise
            if (
                existing.relation_type == relation_type
                and existing.blocking_task_id == blocking_task_id
            ):
                source_after_race = await self.get_task(user_id, task_id)
                return await self._task_link_response(source_after_race, existing, user_id), False
            raise ConflictError("Tasks are already linked with another relation") from error
        await self._record_link_change(source, target, user_id, link, "task_link_added")
        await self._record_link_change(target, source, user_id, link, "task_link_added")
        await self._queue_link_notifications(source, target, user_id, link, "task_link_added")
        await self.session.commit()
        return await self._task_link_response(source, link, user_id), True

    async def delete_task_link(self, user_id: UUID, task_id: UUID, link_id: UUID) -> None:
        await self._lock_active_user(user_id, shared=True)
        source = await self.get_task(user_id, task_id)
        link = await self.repository.get_task_link(link_id)
        if link is None or source.id not in {link.task_a_id, link.task_b_id}:
            raise NotFoundError("Task link not found")
        other_id = link.task_b_id if source.id == link.task_a_id else link.task_a_id
        target = await self.get_task(user_id, other_id)
        await self.require_active_task(source)
        await self.require_active_task(target)
        if target is None:
            raise NotFoundError("Task link not found")
        if not (
            await self.repository.has_project_access(source.project_id, user_id)
            or await self.repository.has_project_access(target.project_id, user_id)
        ):
            raise PermissionDeniedError("Project membership is required to manage links")
        await self._record_link_change(source, target, user_id, link, "task_link_removed")
        await self._record_link_change(target, source, user_id, link, "task_link_removed")
        await self._queue_link_notifications(source, target, user_id, link, "task_link_removed")
        await self.session.delete(link)
        await self.session.commit()

    async def list_task_watchers(self, user_id: UUID, task_id: UUID) -> list[ParticipantSummary]:
        await self.get_task(user_id, task_id)
        return [
            self._participant_summary(user)
            for user in await self.repository.list_task_watchers(task_id)
        ]

    async def add_task_watcher(
        self, user_id: UUID, task_id: UUID, data: WatcherRequest
    ) -> list[ParticipantSummary]:
        await self._lock_active_user(user_id, shared=True)
        task = await self.get_task(user_id, task_id)
        await self.require_active_task(task)
        if not await self.repository.has_project_access(task.project_id, user_id):
            raise PermissionDeniedError("Project membership is required to manage watchers")
        project = await self.repository.get_project(task.project_id)
        if project is None:
            raise NotFoundError("Task not found")
        target_id = data.user_id or user_id
        if target_id != user_id:
            await self._require_watcher_manager(user_id, task, project)
        if target_id not in await self.access.reader_ids(task.project_id, {target_id}):
            raise AdministrativeError(
                422,
                "user_cannot_view_task",
                "User cannot view the task; add them to the project first",
            )
        existing = await self.repository.get_task_watcher(task.id, target_id)
        await self.repository.add_task_watcher(task.id, target_id)
        if existing is None:
            await self._record_history(
                task, user_id, "watcher_added", "watcher", None, await self._display_name(target_id)
            )
        await self.session.commit()
        return [
            self._participant_summary(user)
            for user in await self.repository.list_task_watchers(task.id)
        ]

    async def remove_task_watcher(
        self, user_id: UUID, task_id: UUID, watcher_id: UUID
    ) -> list[ParticipantSummary]:
        await self._lock_active_user(user_id, shared=True)
        task = await self.get_task(user_id, task_id)
        await self.require_active_task(task)
        if not await self.repository.has_project_access(task.project_id, user_id):
            raise PermissionDeniedError("Project membership is required to manage watchers")
        project = await self.repository.get_project(task.project_id)
        if project is None:
            raise NotFoundError("Task not found")
        if watcher_id != user_id:
            await self._require_watcher_manager(user_id, task, project)
        if await self.repository.get_task_watcher(task.id, watcher_id) is None:
            raise NotFoundError("Task watcher not found")
        old_value = await self._display_name(watcher_id)
        await self.repository.remove_task_watcher(task.id, watcher_id)
        await self._record_history(task, user_id, "watcher_removed", "watcher", old_value, None)
        await self.session.commit()
        return [
            self._participant_summary(user)
            for user in await self.repository.list_task_watchers(task.id)
        ]

    async def list_notifications(self, user_id: UUID) -> list[NotificationResponse]:
        return [
            NotificationResponse.model_validate(item)
            for item in await self.repository.list_notifications(user_id)
        ]

    async def unread_notification_count(self, user_id: UUID) -> UnreadCountResponse:
        return UnreadCountResponse(count=await self.repository.count_unread_notifications(user_id))

    async def open_notification(self, user_id: UUID, notification_id: UUID) -> NotificationResponse:
        notification = await self.repository.get_notification(notification_id, user_id)
        if notification is None or notification.recipient_id != user_id:
            raise NotFoundError("Notification not found")
        if notification.task_id is not None:
            await self.get_task(user_id, notification.task_id)
        if notification.read_at is None:
            notification.read_at = datetime.now(UTC)
            await self.session.commit()
        return NotificationResponse.model_validate(notification)

    async def get_board(
        self, user_id: UUID, project_id: UUID, limit: int, state: str = "active"
    ) -> BoardResponse:
        await self.get_project_for_read(user_id, project_id)
        columns = []
        for project_status in await self.repository.list_statuses(project_id):
            tasks = await self.repository.list_tasks_for_status(
                project_id, project_status.id, limit, state=state, user_id=user_id
            )
            next_cursor = None
            if len(tasks) > limit:
                tasks = tasks[:limit]
                next_cursor = (
                    state
                    + ":"
                    + str(project_status.id)
                    + ":"
                    + encode_cursor(tasks[-1].updated_at, tasks[-1].id)
                )
            reasons = await self._assignee_reasons([task.id for task in tasks])
            columns.append(
                BoardColumnResponse(
                    status=StatusResponse.model_validate(project_status),
                    tasks=[
                        await self._task_response(task, reasons, user_id=user_id) for task in tasks
                    ],
                    next_cursor=next_cursor,
                )
            )
        return BoardResponse(project_id=project_id, columns=columns)

    async def get_column_tasks(
        self,
        user_id: UUID,
        project_id: UUID,
        status_id: UUID,
        limit: int,
        cursor: str | None,
        state: str = "active",
    ) -> TaskPageResponse:
        await self.get_project_for_read(user_id, project_id)
        project_status = await self._get_project_status(project_id, status_id)
        if not project_status.is_active:
            raise NotFoundError("Status not found")
        if cursor:
            prefix = state + ":" + str(status_id) + ":"
            if not cursor.startswith(prefix):
                raise AdministrativeError(422, "invalid_cursor", "Cursor does not match filters")
            cursor = cursor[len(prefix) :]
        page = await self.repository.list_tasks_for_status(
            project_id,
            status_id,
            limit,
            self._decode_cursor(cursor) if cursor else None,
            state=state,
            user_id=user_id,
        )
        next_cursor = None
        if len(page) > limit:
            page = page[:limit]
            next_cursor = (
                state + ":" + str(status_id) + ":" + encode_cursor(page[-1].updated_at, page[-1].id)
            )
        reasons = await self._assignee_reasons([task.id for task in page])
        return TaskPageResponse(
            tasks=[await self._task_response(task, reasons, user_id=user_id) for task in page],
            next_cursor=next_cursor,
        )

    async def get_task_history(
        self, user_id: UUID, task_id: UUID, limit: int, cursor: str | None
    ) -> TaskHistoryPageResponse:
        await self.get_task(user_id, task_id)
        page = await self.repository.list_task_history(
            task_id, limit, self._decode_cursor(cursor) if cursor else None, user_id=user_id
        )
        next_cursor = None
        if len(page) > limit:
            page = page[:limit]
            next_cursor = encode_cursor(page[-1].created_at, page[-1].id)
        return TaskHistoryPageResponse(
            entries=[
                TaskHistoryResponse(
                    id=item.id,
                    task_id=item.task_id,
                    changed_by=item.changed_by,
                    actor=ProfileResponse.model_validate(item.actor.profile),
                    from_status_id=item.from_status_id,
                    to_status_id=item.to_status_id,
                    event_type=item.event_type,
                    field_name=item.field_name,
                    old_value=item.old_value,
                    new_value=item.new_value,
                    created_at=item.created_at,
                )
                for item in page
            ],
            next_cursor=next_cursor,
        )

    async def _get_project_status(self, project_id: UUID, status_id: UUID) -> ProjectStatus:
        project_status = await self.repository.get_status(status_id)
        if project_status is None or project_status.project_id != project_id:
            raise NotFoundError("Status not found")
        return project_status

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
        try:
            return decode_cursor(cursor)
        except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
            raise InvalidWorkflowError("Invalid cursor") from exc

    async def _assignee_reasons(self, task_ids: list[UUID]) -> dict[UUID, list[str]]:
        states = await MembershipRepository(self.session).assignee_states(task_ids)
        result = {}
        for task_id, (active, organization_state, project_state) in states.items():
            reasons = []
            if not active:
                reasons.append("blocked")
            if organization_state in (None, "revoked"):
                reasons.append("organization_membership_revoked")
            if project_state in (None, "revoked"):
                reasons.append("project_membership_revoked")
            result[task_id] = reasons
        return result

    async def _task_response(
        self, task: Task, reasons: dict[UUID, list[str]] | None = None, *, user_id: UUID
    ) -> TaskResponse:
        watchers = await self.repository.list_task_watchers(task.id)
        reporter = await self.repository.get_user(task.reporter_id)
        assignee = (
            await self.repository.get_user(task.assignee_id)
            if task.assignee_id is not None
            else None
        )
        if reporter is None or reporter.profile is None:
            raise NotFoundError("Task reporter not found")
        assignee_summary = (
            AssigneeSummary.model_validate(self._participant_summary(assignee).model_dump())
            if assignee is not None
            else None
        )
        if assignee_summary is not None:
            if reasons is None:
                reasons = await self._assignee_reasons([task.id])
            assignee_summary.unavailable_reasons = reasons.get(task.id, [])
        return TaskResponse(
            capabilities=await self.task_capabilities(user_id, task),
            id=task.id,
            archived_at=task.archived_at,
            project_id=task.project_id,
            status_id=task.status_id,
            slug=task.slug,
            title=task.title,
            description=task.description,
            created_by=task.created_by,
            reporter_id=task.reporter_id,
            assignee_id=task.assignee_id,
            story_points=task.story_points,
            due_date=task.due_date,
            priority=task.priority,
            reporter=self._participant_summary(reporter),
            assignee=assignee_summary,
            watchers=[self._participant_summary(user) for user in watchers],
            created_at=task.created_at,
            updated_at=task.updated_at,
        )

    @staticmethod
    def _task_link_summary(
        task: Task, project: Project, status: ProjectStatus, *, can_edit: bool = False
    ) -> TaskLinkTaskSummary:
        return TaskLinkTaskSummary(
            can_edit=can_edit and task.archived_at is None,
            id=task.id,
            archived_at=task.archived_at,
            slug=task.slug,
            title=task.title,
            project_id=project.id,
            project_name=project.name,
            status_id=status.id,
            status_name=status.name,
        )

    async def _task_link_response(
        self, source: Task, link: TaskLink, user_id: UUID
    ) -> TaskLinkResponse:
        other_id = link.task_b_id if source.id == link.task_a_id else link.task_a_id
        other = await self.repository.get_task(other_id)
        if other is None:
            raise NotFoundError("Linked task not found")
        project = await self.repository.get_project(other.project_id)
        status = await self.repository.get_status(other.status_id)
        creator = await self.repository.get_user(link.created_by)
        if project is None or status is None or creator is None or creator.profile is None:
            raise NotFoundError("Linked task not found")
        if link.relation_type == "related":
            relation_type: Literal["blocks", "depends_on", "related"] = "related"
        elif link.blocking_task_id == source.id:
            relation_type = "blocks"
        else:
            relation_type = "depends_on"
        editable = await self.editable_projects(user_id, project.organization_id)
        return TaskLinkResponse(
            can_delete=source.archived_at is None
            and other.archived_at is None
            and (source.project_id in editable or other.project_id in editable),
            id=link.id,
            relation_type=relation_type,
            task=self._task_link_summary(
                other, project, status, can_edit=other.project_id in editable
            ),
            created_by=self._participant_summary(creator),
            created_at=link.created_at,
        )

    async def _record_link_change(
        self, task: Task, other: Task, actor_id: UUID, link: TaskLink, event_type: str
    ) -> None:
        relation = (
            "related"
            if link.relation_type == "related"
            else "blocks"
            if link.blocking_task_id == task.id
            else "depends_on"
        )
        await self._record_history(
            task,
            actor_id,
            event_type,
            "links",
            None if event_type == "task_link_added" else f"{relation}: {other.slug} {other.title}",
            f"{relation}: {other.slug} {other.title}" if event_type == "task_link_added" else None,
        )

    async def _queue_link_notifications(
        self, source: Task, target: Task, actor_id: UUID, link: TaskLink, event_type: str
    ) -> None:
        recipients: set[UUID] = set()
        for task in (source, target):
            recipients.add(task.reporter_id)
            if task.assignee_id is not None:
                recipients.add(task.assignee_id)
            recipients.update(await self.repository.list_task_watcher_ids(task.id))
        payload = json.dumps(
            {
                "project_id": str(source.project_id),
                "linked_task_id": str(target.id),
                "link_id": str(link.id),
                "tab": "links",
            },
            separators=(",", ":"),
        )
        action = "linked" if event_type == "task_link_added" else "unlinked"
        allowed = await self.access.reader_ids(source.project_id, recipients)
        allowed &= await self.access.reader_ids(target.project_id, recipients)
        for recipient_id in (recipients & allowed) - {actor_id}:
            self.repository.add_notification(
                recipient_id=recipient_id,
                task_id=source.id,
                event_type=event_type,
                message=f"Task {source.slug} {action} with {target.slug}",
                event_data=payload,
            )

    @staticmethod
    def _participant_summary(user: User) -> ParticipantSummary:
        if user.profile is None:
            raise NotFoundError("User profile not found")
        return ParticipantSummary(
            id=user.id,
            first_name=user.profile.first_name,
            last_name=user.profile.last_name,
            is_active=user.is_active,
        )

    async def _require_organization_user(self, organization_id: UUID, user_id: UUID) -> User:
        user = await self.repository.get_user(user_id)
        member = await self.repository.get_organization_member(organization_id, user_id)
        if user is None or not user.is_active or member is None or member.state != "active":
            raise InvalidWorkflowError("User must belong to the task organization")
        return user

    async def _record_history(
        self,
        task: Task,
        actor_id: UUID,
        event_type: str,
        field_name: str,
        old_value: str | None,
        new_value: str | None,
    ) -> None:
        self.session.add(
            TaskHistory(
                task_id=task.id,
                changed_by=actor_id,
                event_type=event_type,
                field_name=field_name,
                old_value=old_value,
                new_value=new_value,
            )
        )

    async def _display_name(self, user_id: UUID | None) -> str | None:
        if user_id is None:
            return None
        user = await self.repository.get_user(user_id)
        if user is None or user.profile is None:
            return "Unknown user"
        return f"{user.profile.first_name} {user.profile.last_name}"

    async def _queue_notifications(
        self,
        task: Task,
        actor_id: UUID,
        events: list[tuple[str, str, dict[str, str]]],
    ) -> None:
        if not events:
            return
        watcher_ids = set(await self.repository.list_task_watcher_ids(task.id))
        watcher_ids &= await self.access.reader_ids(task.project_id, watcher_ids)
        for event_type, message, event_data in events:
            payload = json.dumps(event_data, separators=(",", ":"))
            for watcher_id in watcher_ids:
                if watcher_id != actor_id:
                    self.repository.add_notification(
                        recipient_id=watcher_id,
                        task_id=task.id,
                        event_type=event_type,
                        message=message,
                        event_data=payload,
                    )

    async def _queue_deadline_change_notifications(self, task: Task, actor_id: UUID) -> None:
        project = await self.repository.get_project(task.project_id)
        if project is None:
            return
        role_ids = {task.reporter_id}
        if task.assignee_id is not None:
            role_ids.add(task.assignee_id)
        candidates = role_ids | set(await self.repository.list_task_watcher_ids(task.id))
        recipients = await self.access.reader_ids(task.project_id, candidates)
        due_date = task.due_date.isoformat() if task.due_date is not None else None
        if due_date is None:
            message = f"Deadline removed from {task.slug}"
        else:
            message = f"Deadline for {task.slug} changed to {due_date}"
        payload = json.dumps(
            {"project_id": str(task.project_id), "due_date": due_date}, separators=(",", ":")
        )
        for recipient_id in recipients - {actor_id}:
            self.repository.add_notification(
                recipient_id=recipient_id,
                task_id=task.id,
                event_type="due_date_changed",
                message=message,
                event_data=payload,
            )

    async def _require_watcher_manager(self, user_id: UUID, task: Task, project: Project) -> None:
        if user_id != task.assignee_id and not await self.administration.can_manage(
            user_id, project.organization_id, project.id
        ):
            raise PermissionDeniedError("Only the scoped manager or assignee can manage watchers")

    async def _lock_active_user(self, user_id: UUID, *, shared: bool = False) -> None:
        await AdministrationRepository(self.session).lock_lifecycle(shared=shared)
        self._response_permissions.clear()
        self._response_projects.clear()
        self._editable_scopes.clear()
        user = await SessionRepository(self.session).lock_user(user_id)
        if user is None or not user.is_active:
            raise NotFoundError("User not found")
        await SessionService(self.session).recheck_request_session(user_id)

    @staticmethod
    def _require_confirmation(data: ConfirmRequest) -> None:
        if not data.confirm:
            raise InvalidWorkflowError("Explicit confirmation is required")

    async def _renumber(self, statuses: list[ProjectStatus]) -> None:
        for index, project_status in enumerate(statuses):
            project_status.position = -(index + 1)
        await self.session.flush()
        for index, project_status in enumerate(statuses):
            project_status.position = index
        await self.session.flush()
