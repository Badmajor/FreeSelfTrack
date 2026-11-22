import base64
from uuid import UUID, uuid4

from auth_helpers import authenticated_id, put_member, seed_account, seed_manager, set_system_admin
from httpx import AsyncClient


async def authenticate(client: AsyncClient, user_id: UUID) -> dict[str, str]:
    email = f"{user_id}@example.com"
    await seed_account(email)
    response = await client.post(
        "/api/auth/login",
        json={
            "email": email.upper(),
            "password": "correct horse battery staple",
            "first_name": "Test",
            "last_name": "User",
        },
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def create_organization(client: AsyncClient, headers: dict[str, str], name: str) -> dict:
    await set_system_admin(headers)
    response = await client.post("/api/organizations", json={"name": name}, headers=headers)
    await set_system_admin(headers, False)
    await seed_manager(headers, "organization", response.json()["id"])
    assert response.status_code == 201
    return response.json()


async def create_project(
    client: AsyncClient, headers: dict[str, str], organization_id: str, name: str
) -> dict:
    response = await client.post(
        "/api/projects",
        json={"organization_id": organization_id, "name": name},
        headers=headers,
    )
    assert response.status_code == 201
    await seed_manager(headers, "project", response.json()["id"])
    return response.json()


async def create_status(
    client: AsyncClient, headers: dict[str, str], project_id: str, name: str
) -> dict:
    response = await client.post(
        f"/api/projects/{project_id}/statuses", json={"name": name}, headers=headers
    )
    assert response.status_code == 201
    return response.json()


async def test_create_organization_project_status_and_task(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    headers = await authenticate(client, user_ids[0])
    organization = await create_organization(client, headers, "Acme")
    project = await create_project(client, headers, organization["id"], "Tracker")
    projects_response = await client.get(
        f"/api/organizations/{organization['id']}/projects", headers=headers
    )
    assert projects_response.status_code == 200
    assert projects_response.json()["items"][0]["organization_slug"] == organization["slug"]
    assert projects_response.json()["items"][0]["slug"] == project["slug"]
    project_status = await create_status(client, headers, project["id"], "Backlog")

    response = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "First task", "status_id": project_status["id"]},
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["project_id"] == project["id"]
    assert response.json()["status_id"] == project_status["id"]
    assert response.json()["slug"] == "TRA-1"


async def test_task_reference_requires_task_read_access(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    headers = await authenticate(client, user_ids[0])
    outsider_headers = await authenticate(client, user_ids[1])
    organization = await create_organization(client, headers, "Reference Org")
    project = await create_project(client, headers, organization["id"], "Reference Project")
    status = await create_status(client, headers, project["id"], "Ready")
    task_response = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "Linked task", "status_id": status["id"]},
        headers=headers,
    )
    assert task_response.status_code == 201

    task_id = UUID(task_response.json()["id"])
    compact_reference = base64.urlsafe_b64encode(task_id.bytes).decode().rstrip("=")
    resolved_compact = await client.get(
        f"/api/task-references/{compact_reference}/{task_response.json()['slug']}",
        headers=headers,
    )
    denied_compact = await client.get(
        f"/api/task-references/{compact_reference}/{task_response.json()['slug']}",
        headers=outsider_headers,
    )
    wrong_slug = await client.get(
        f"/api/task-references/{compact_reference}/WRONG-999", headers=headers
    )

    assert resolved_compact.status_code == 200
    assert resolved_compact.json()["id"] == task_response.json()["id"]
    assert denied_compact.status_code == 404
    assert wrong_slug.status_code == 404


async def test_status_creation_requires_project_owner_and_valid_name(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    member_headers = await authenticate(client, user_ids[1])
    organization = await create_organization(client, owner_headers, "Acme")
    project = await create_project(client, owner_headers, organization["id"], "Tracker")

    add_org_member = await put_member(
        client,
        f"/api/organizations/{organization['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    assert add_org_member.status_code == 200

    add_member = await put_member(
        client,
        f"/api/projects/{project['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    assert add_member.status_code == 200

    member_attempt = await client.post(
        f"/api/projects/{project['id']}/statuses",
        json={"name": "Review"},
        headers=member_headers,
    )
    assert member_attempt.status_code == 403

    for invalid_name in ("   ", "x" * 121):
        response = await client.post(
            f"/api/projects/{project['id']}/statuses",
            json={"name": invalid_name},
            headers=owner_headers,
        )
        assert response.status_code == 422

    outsider_attempt = await client.post(
        f"/api/projects/{project['id']}/statuses",
        json={"name": "Review"},
        headers=await authenticate(client, UUID(int=3)),
    )
    assert outsider_attempt.status_code == 404


async def test_statuses_are_returned_in_workflow_order(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    headers = await authenticate(client, user_ids[0])
    organization = await create_organization(client, headers, "Acme")
    project = await create_project(client, headers, organization["id"], "Tracker")
    statuses = (await client.get(f"/api/projects/{project['id']}/statuses", headers=headers)).json()
    backlog, in_progress, done = statuses
    review = await create_status(client, headers, project["id"], "Review")

    response = await client.post(
        f"/api/projects/{project['id']}/statuses/reorder",
        json={"status_ids": [review["id"], backlog["id"], in_progress["id"], done["id"]]},
        headers=headers,
    )
    assert response.status_code == 200

    response = await client.get(f"/api/projects/{project['id']}/statuses", headers=headers)
    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == [
        "Review",
        "Backlog",
        "In Progress",
        "Done",
    ]


async def test_status_reorder_permissions_validation_and_task_integrity(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    member_headers = await authenticate(client, user_ids[1])
    outsider_headers = await authenticate(client, UUID(int=3))
    organization = await create_organization(client, owner_headers, "Acme")
    project = await create_project(client, owner_headers, organization["id"], "Tracker")
    await put_member(
        client,
        f"/api/organizations/{organization['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    await put_member(
        client,
        f"/api/projects/{project['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    statuses_response = await client.get(
        f"/api/projects/{project['id']}/statuses", headers=owner_headers
    )
    statuses = statuses_response.json()
    task_response = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "Stable task", "status_id": statuses[0]["id"]},
        headers=owner_headers,
    )
    assert task_response.status_code == 201
    task_id = task_response.json()["id"]

    reordered = await client.post(
        f"/api/projects/{project['id']}/statuses/reorder",
        json={"status_ids": [item["id"] for item in reversed(statuses)]},
        headers=owner_headers,
    )
    assert reordered.status_code == 200
    assert [item["id"] for item in reordered.json()] == [item["id"] for item in reversed(statuses)]
    assert [item["position"] for item in reordered.json()] == list(range(len(statuses)))

    unchanged_task = await client.get(f"/api/tasks/{task_id}", headers=owner_headers)
    assert unchanged_task.json()["status_id"] == statuses[0]["id"]

    member_attempt = await client.post(
        f"/api/projects/{project['id']}/statuses/reorder",
        json={"status_ids": [item["id"] for item in statuses]},
        headers=member_headers,
    )
    assert member_attempt.status_code == 403
    outsider_attempt = await client.post(
        f"/api/projects/{project['id']}/statuses/reorder",
        json={"status_ids": [item["id"] for item in statuses]},
        headers=outsider_headers,
    )
    assert outsider_attempt.status_code == 404

    invalid = await client.post(
        f"/api/projects/{project['id']}/statuses/reorder",
        json={"status_ids": [statuses[0]["id"], statuses[0]["id"]]},
        headers=owner_headers,
    )
    assert invalid.status_code == 422


async def test_cross_project_status_is_rejected(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    headers = await authenticate(client, user_ids[0])
    organization = await create_organization(client, headers, "Acme")
    first_project = await create_project(client, headers, organization["id"], "One")
    second_project = await create_project(client, headers, organization["id"], "Two")
    second_status = await create_status(client, headers, second_project["id"], "Backlog")

    response = await client.post(
        f"/api/projects/{first_project['id']}/tasks",
        json={"title": "Invalid task", "status_id": second_status["id"]},
        headers=headers,
    )
    assert response.status_code == 422


async def test_organization_manager_can_read_foreign_project(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    first_headers = await authenticate(client, user_ids[0])
    second_headers = await authenticate(client, user_ids[1])
    await create_organization(client, first_headers, "First")
    second_org = await create_organization(client, second_headers, "Second")
    second_project = await create_project(client, second_headers, second_org["id"], "Private")

    response = await client.get(f"/api/projects/{second_project['id']}", headers=first_headers)
    assert response.status_code == 200

    response = await client.post(
        "/api/projects",
        json={"organization_id": second_org["id"], "name": "Intrusion"},
        headers=first_headers,
    )
    assert response.status_code == 403  # OM can read globally but cannot create here.


async def test_protected_endpoint_requires_bearer_token(client: AsyncClient) -> None:
    response = await client.post("/api/organizations", json={"name": "Acme"})
    assert response.status_code == 401

    response = await client.post(
        "/api/organizations",
        json={"name": "Acme"},
        headers={"X-User-ID": str(uuid4())},
    )
    assert response.status_code == 401


async def test_membership_authorization_ownership_and_soft_delete_lifecycle(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    member_headers = await authenticate(client, user_ids[1])
    outsider_id = uuid4()
    outsider_headers = await authenticate(client, outsider_id)
    member_email = f"{user_ids[1]}@example.com"
    outsider_email = f"{outsider_id}@example.com"

    organization = await create_organization(client, owner_headers, "Acme")
    organization_id = organization["id"]
    add_member = await put_member(
        client,
        f"/api/organizations/{organization_id}/members",
        json={"email": member_email},
        headers=owner_headers,
    )
    assert add_member.status_code == 200
    assert add_member.json()["user"]["id"] == str(authenticated_id(member_headers))

    duplicate_member = await put_member(
        client,
        f"/api/organizations/{organization_id}/members",
        json={"email": member_email.upper()},
        headers=owner_headers,
    )
    assert duplicate_member.status_code == 200

    denied_add = await put_member(
        client,
        f"/api/organizations/{organization_id}/members",
        json={"email": outsider_email},
        headers=member_headers,
    )
    assert denied_add.status_code == 403

    outsider_view = await client.get(
        f"/api/organizations/{organization_id}", headers=outsider_headers
    )
    assert outsider_view.status_code == 404

    project = await create_project(client, owner_headers, organization_id, "Private project")
    project_id = project["id"]
    project_member = await put_member(
        client,
        f"/api/projects/{project_id}/members",
        json={"email": member_email},
        headers=owner_headers,
    )
    assert project_member.status_code == 200

    member_project_view = await client.get(f"/api/projects/{project_id}", headers=member_headers)
    assert member_project_view.status_code == 200
    non_owner_manage = await put_member(
        client,
        f"/api/projects/{project_id}/members",
        json={"email": outsider_email},
        headers=member_headers,
    )
    assert non_owner_manage.status_code == 403

    transfer_project = await client.post(
        f"/api/projects/{project_id}/transfer-ownership",
        json={"email": member_email},
        headers=owner_headers,
    )
    assert transfer_project.status_code == 404

    transfer_organization = await client.post(
        f"/api/organizations/{organization_id}/transfer-ownership",
        json={"email": member_email},
        headers=owner_headers,
    )
    assert transfer_organization.status_code == 404
    await set_system_admin(member_headers)

    add_outsider_to_org = await put_member(
        client,
        f"/api/organizations/{organization_id}/members",
        json={"email": outsider_email},
        headers=member_headers,
    )
    assert add_outsider_to_org.status_code == 200
    add_outsider_to_project = await put_member(
        client,
        f"/api/projects/{project_id}/members",
        json={"email": outsider_email},
        headers=member_headers,
    )
    assert add_outsider_to_project.status_code == 200

    remove_old_owner = await client.delete(
        f"/api/projects/{project_id}/members/{authenticated_id(owner_headers)}",
        headers=member_headers,
    )
    assert remove_old_owner.status_code == 204
    removed_owner_view = await client.get(f"/api/projects/{project_id}", headers=owner_headers)
    assert removed_owner_view.status_code == 200

    missing_confirmation = await client.request(
        "POST",
        f"/api/projects/{project_id}/archive",
        json={"confirm": False},
        headers=member_headers,
    )
    assert missing_confirmation.status_code == 422
    deleted_project = await client.request(
        "POST",
        f"/api/projects/{project_id}/archive",
        json={"confirm": True},
        headers=member_headers,
    )
    assert deleted_project.status_code == 200
    hidden_project = await client.get(f"/api/projects/{project_id}", headers=member_headers)
    assert hidden_project.status_code == 200

    restored_project = await client.post(
        f"/api/projects/{project_id}/restore", headers=member_headers
    )
    assert restored_project.status_code == 200

    deleted_organization = await client.request(
        "POST",
        f"/api/organizations/{organization_id}/archive",
        json={"confirm": True},
        headers=member_headers,
    )
    assert deleted_organization.status_code == 200
    hidden_organization = await client.get(
        f"/api/organizations/{organization_id}", headers=member_headers
    )
    assert hidden_organization.status_code == 200
    restore_organization = await client.post(
        f"/api/organizations/{organization_id}/restore", headers=member_headers
    )
    assert restore_organization.status_code == 200

    await client.request(
        "POST",
        f"/api/projects/{project_id}/archive",
        json={"confirm": True},
        headers=member_headers,
    )
    await client.request(
        "POST",
        f"/api/organizations/{organization_id}/archive",
        json={"confirm": True},
        headers=member_headers,
    )
    restore_while_organization_deleted = await client.post(
        f"/api/projects/{project_id}/restore", headers=member_headers
    )
    assert restore_while_organization_deleted.status_code == 409
    await client.post(f"/api/organizations/{organization_id}/restore", headers=member_headers)
    restored_after_parent = await client.post(
        f"/api/projects/{project_id}/restore", headers=member_headers
    )
    assert restored_after_parent.status_code == 200


async def test_board_move_history_and_independent_cursor_page(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    member_headers = await authenticate(client, user_ids[1])
    organization = await create_organization(client, owner_headers, "Acme")
    project = await create_project(client, owner_headers, organization["id"], "Tracker")
    statuses = (
        await client.get(f"/api/projects/{project['id']}/statuses", headers=owner_headers)
    ).json()
    backlog, in_progress, done = statuses

    await put_member(
        client,
        f"/api/organizations/{organization['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    add_member = await put_member(
        client,
        f"/api/projects/{project['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    assert add_member.status_code == 200
    task = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "Move me", "status_id": backlog["id"]},
        headers=owner_headers,
    )
    assert task.status_code == 201
    task_id = task.json()["id"]

    moved = await client.patch(
        f"/api/tasks/{task_id}",
        json={"status_id": in_progress["id"]},
        headers=member_headers,
    )
    assert moved.status_code == 200
    history = await client.get(f"/api/tasks/{task_id}/history", headers=owner_headers)
    assert history.status_code == 200
    assert len(history.json()["entries"]) == 1
    assert history.json()["entries"][0]["from_status_id"] == backlog["id"]
    assert history.json()["entries"][0]["to_status_id"] == in_progress["id"]
    no_op = await client.patch(
        f"/api/tasks/{task_id}",
        json={"status_id": in_progress["id"]},
        headers=member_headers,
    )
    assert no_op.status_code == 200
    history_after_no_op = await client.get(f"/api/tasks/{task_id}/history", headers=owner_headers)
    assert len(history_after_no_op.json()["entries"]) == 1

    board = await client.get(f"/api/projects/{project['id']}/board?limit=1", headers=member_headers)
    assert board.status_code == 200
    assert [column["status"]["name"] for column in board.json()["columns"]] == [
        "Backlog",
        "In Progress",
        "Done",
    ]
    in_progress_column = next(
        column for column in board.json()["columns"] if column["status"]["id"] == in_progress["id"]
    )
    assert in_progress_column["tasks"][0]["id"] == task_id


async def test_status_archive_is_owner_only_and_requires_empty_non_last_status(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    member_headers = await authenticate(client, user_ids[1])
    organization = await create_organization(client, owner_headers, "Acme")
    project = await create_project(client, owner_headers, organization["id"], "Tracker")
    await put_member(
        client,
        f"/api/organizations/{organization['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    member = await put_member(
        client,
        f"/api/projects/{project['id']}/members",
        json={"email": f"{user_ids[1]}@example.com"},
        headers=owner_headers,
    )
    assert member.status_code == 200
    statuses = (
        await client.get(f"/api/projects/{project['id']}/statuses", headers=owner_headers)
    ).json()
    backlog, in_progress, done = statuses

    denied = await client.delete(
        f"/api/projects/{project['id']}/statuses/{done['id']}", headers=member_headers
    )
    assert denied.status_code == 403
    task = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "Blocking task", "status_id": done["id"]},
        headers=owner_headers,
    )
    assert task.status_code == 201
    blocked = await client.delete(
        f"/api/projects/{project['id']}/statuses/{done['id']}", headers=owner_headers
    )
    assert blocked.status_code == 409
    await client.patch(
        f"/api/tasks/{task.json()['id']}",
        json={"status_id": backlog["id"]},
        headers=owner_headers,
    )
    another_completing = await client.patch(
        f"/api/projects/{project['id']}/statuses/{in_progress['id']}",
        json={"is_completed": True},
        headers=owner_headers,
    )
    assert another_completing.status_code == 200
    archived = await client.delete(
        f"/api/projects/{project['id']}/statuses/{done['id']}", headers=owner_headers
    )
    assert archived.status_code == 200
    assert archived.json()["is_active"] is False
    archive = await client.get(
        f"/api/projects/{project['id']}/statuses/archive", headers=owner_headers
    )
    assert [item["id"] for item in archive.json()] == [done["id"]]
    member_archive = await client.get(
        f"/api/projects/{project['id']}/statuses/archive", headers=member_headers
    )
    assert member_archive.status_code == 200
    assert [item["id"] for item in member_archive.json()] == [done["id"]]
    restored = await client.post(
        f"/api/projects/{project['id']}/statuses/{done['id']}/restore", headers=owner_headers
    )
    assert restored.status_code == 200
    assert restored.json()["is_active"] is True
    await client.patch(
        f"/api/tasks/{task.json()['id']}",
        json={"status_id": done["id"]},
        headers=owner_headers,
    )

    for status_item in (backlog, in_progress):
        response = await client.delete(
            f"/api/projects/{project['id']}/statuses/{status_item['id']}", headers=owner_headers
        )
        assert response.status_code == 200
    last = await client.delete(
        f"/api/projects/{project['id']}/statuses/{done['id']}", headers=owner_headers
    )
    assert last.status_code == 409


async def test_project_requires_an_active_completing_status(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_headers = await authenticate(client, user_ids[0])
    organization = await create_organization(client, owner_headers, "Workflow")
    project = await create_project(client, owner_headers, organization["id"], "Tracker")
    statuses = (
        await client.get(f"/api/projects/{project['id']}/statuses", headers=owner_headers)
    ).json()
    done = next(status for status in statuses if status["name"] == "Done")
    backlog = next(status for status in statuses if status["name"] == "Backlog")

    assert done["is_completed"] is True
    assert sum(status["is_completed"] for status in statuses) == 1

    disable_last = await client.patch(
        f"/api/projects/{project['id']}/statuses/{done['id']}",
        json={"is_completed": False},
        headers=owner_headers,
    )
    assert disable_last.status_code == 409
    archive_last = await client.delete(
        f"/api/projects/{project['id']}/statuses/{done['id']}",
        headers=owner_headers,
    )
    assert archive_last.status_code == 409

    second = await client.patch(
        f"/api/projects/{project['id']}/statuses/{backlog['id']}",
        json={"is_completed": True},
        headers=owner_headers,
    )
    assert second.status_code == 200
    disable_done = await client.patch(
        f"/api/projects/{project['id']}/statuses/{done['id']}",
        json={"is_completed": False},
        headers=owner_headers,
    )
    assert disable_done.status_code == 200
    assert disable_done.json()["is_completed"] is False


async def test_task_participants_watchers_and_notifications(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_login_id, organization_login_id = user_ids
    owner_headers = await authenticate(client, owner_login_id)
    organization_user_headers = await authenticate(client, organization_login_id)
    outsider_login_id = uuid4()
    outsider_headers = await authenticate(client, outsider_login_id)
    organization = await create_organization(client, owner_headers, "Acme")
    owner_id = authenticated_id(owner_headers)
    project = await create_project(client, owner_headers, organization["id"], "Tracker")
    statuses = (
        await client.get(f"/api/projects/{project['id']}/statuses", headers=owner_headers)
    ).json()
    backlog, in_progress, _ = statuses

    added_to_org = await put_member(
        client,
        f"/api/organizations/{organization['id']}/members",
        json={"email": f"{organization_login_id}@example.com"},
        headers=owner_headers,
    )
    assert added_to_org.status_code == 200
    organization_user_id = UUID(added_to_org.json()["user"]["id"])
    await put_member(
        client,
        f"/api/projects/{project['id']}/members",
        headers=owner_headers,
        json={"email": f"{organization_login_id}@example.com"},
    )

    task = await client.post(
        f"/api/projects/{project['id']}/tasks",
        json={"title": "Participants", "status_id": backlog["id"]},
        headers=owner_headers,
    )
    assert task.status_code == 201
    task_body = task.json()
    task_id = task_body["id"]
    assert task_body["created_by"] == str(owner_id)
    assert task_body["reporter_id"] == str(owner_id)
    assert task_body["assignee_id"] is None
    assert task_body["watchers"] == []

    outsider_assignment = await client.patch(
        f"/api/tasks/{task_id}",
        json={"assignee_id": str(outsider_login_id)},
        headers=owner_headers,
    )
    assert outsider_assignment.status_code == 422

    add_watcher = await client.post(
        f"/api/tasks/{task_id}/watchers",
        json={"user_id": str(organization_user_id)},
        headers=owner_headers,
    )
    assert add_watcher.status_code == 200
    assert [item["id"] for item in add_watcher.json()] == [str(organization_user_id)]
    duplicate_watcher = await client.post(
        f"/api/tasks/{task_id}/watchers",
        json={"user_id": str(organization_user_id)},
        headers=owner_headers,
    )
    assert duplicate_watcher.status_code == 200
    project_members = await client.get(
        f"/api/projects/{project['id']}/members", headers=owner_headers
    )
    assert organization_user_id in {
        UUID(item["user"]["id"]) for item in project_members.json()["items"]
    }

    self_assigned = await client.patch(
        f"/api/tasks/{task_id}",
        json={"assignee_id": str(organization_user_id)},
        headers=organization_user_headers,
    )
    assert self_assigned.status_code == 200
    assert self_assigned.json()["assignee_id"] == str(organization_user_id)
    assert self_assigned.json()["assignee"] == {
        "unavailable_reasons": [],
        "is_active": True,
        "id": str(organization_user_id),
        "first_name": "Test",
        "last_name": "User",
    }

    owner_changes_title = await client.patch(
        f"/api/tasks/{task_id}",
        json={"title": "Participants updated", "status_id": in_progress["id"]},
        headers=owner_headers,
    )
    assert owner_changes_title.status_code == 200
    owner_changes_participants = await client.patch(
        f"/api/tasks/{task_id}",
        json={
            "description": "Updated details",
            "reporter_id": str(organization_user_id),
            "assignee_id": None,
        },
        headers=owner_headers,
    )
    assert owner_changes_participants.status_code == 200
    notifications = await client.get("/api/notifications", headers=organization_user_headers)
    assert notifications.status_code == 200
    notification_types = {item["event_type"] for item in notifications.json()}
    required_notification_types = {
        "title_changed",
        "status_changed",
        "description_changed",
        "reporter_changed",
        "assignee_changed",
    }
    assert required_notification_types.issubset(notification_types)
    unread = await client.get("/api/notifications/unread-count", headers=organization_user_headers)
    assert unread.status_code == 200
    unread_before_open = unread.json()["count"]
    assert unread_before_open >= 2

    notification_id = notifications.json()[0]["id"]
    opened = await client.post(
        f"/api/notifications/{notification_id}/open", headers=organization_user_headers
    )
    assert opened.status_code == 200
    assert opened.json()["read_at"] is not None
    unread_after_open = await client.get(
        "/api/notifications/unread-count", headers=organization_user_headers
    )
    assert unread_after_open.json()["count"] == unread_before_open - 1
    opened_again = await client.post(
        f"/api/notifications/{notification_id}/open", headers=organization_user_headers
    )
    assert opened_again.status_code == 200
    assert (
        await client.get("/api/notifications/unread-count", headers=organization_user_headers)
    ).json()["count"] == unread_after_open.json()["count"]

    forbidden_open = await client.post(
        f"/api/notifications/{notification_id}/open", headers=outsider_headers
    )
    assert forbidden_open.status_code == 404
    removed_watcher = await client.delete(
        f"/api/tasks/{task_id}/watchers/{organization_user_id}", headers=organization_user_headers
    )
    assert removed_watcher.status_code == 200
    remaining_members = await client.get(
        f"/api/projects/{project['id']}/members", headers=owner_headers
    )
    assert organization_user_id in {
        UUID(item["user"]["id"]) for item in remaining_members.json()["items"]
    }


async def test_task_participant_permission_matrix_and_organization_isolation(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner_login_id, member_login_id = user_ids
    regular_login_id = uuid4()
    foreign_login_id = uuid4()
    owner_headers = await authenticate(client, owner_login_id)
    member_headers = await authenticate(client, member_login_id)
    regular_headers = await authenticate(client, regular_login_id)
    foreign_headers = await authenticate(client, foreign_login_id)

    organization = await create_organization(client, owner_headers, "Acme")
    organization_id = organization["id"]
    member_user_id = UUID(int=0)
    regular_user_id = UUID(int=0)
    for login_id in (member_login_id, regular_login_id):
        response = await put_member(
            client,
            f"/api/organizations/{organization_id}/members",
            json={"email": f"{login_id}@example.com"},
            headers=owner_headers,
        )
        assert response.status_code == 200
        if login_id == member_login_id:
            member_user_id = UUID(response.json()["user"]["id"])
        else:
            regular_user_id = UUID(response.json()["user"]["id"])

    project = await create_project(client, owner_headers, organization_id, "Tracker")
    project_id = project["id"]
    for login_id in (member_login_id, regular_login_id):
        response = await put_member(
            client,
            f"/api/projects/{project_id}/members",
            json={"email": f"{login_id}@example.com"},
            headers=owner_headers,
        )
        assert response.status_code == 200
    statuses = (
        await client.get(f"/api/projects/{project_id}/statuses", headers=owner_headers)
    ).json()
    task = await client.post(
        f"/api/projects/{project_id}/tasks",
        json={"title": "Permission matrix", "status_id": statuses[0]["id"]},
        headers=owner_headers,
    )
    assert task.status_code == 201
    task_id = task.json()["id"]

    self_assigned = await client.patch(
        f"/api/tasks/{task_id}",
        json={"assignee_id": str(member_user_id)},
        headers=member_headers,
    )
    assert self_assigned.status_code == 200
    regular_assignee_change = await client.patch(
        f"/api/tasks/{task_id}",
        json={"assignee_id": str(regular_user_id)},
        headers=regular_headers,
    )
    assert regular_assignee_change.status_code == 200
    regular_reporter_change = await client.patch(
        f"/api/tasks/{task_id}",
        json={"reporter_id": str(regular_user_id)},
        headers=regular_headers,
    )
    assert regular_reporter_change.status_code == 200

    owner_reporter_change = await client.patch(
        f"/api/tasks/{task_id}",
        json={"reporter_id": str(member_user_id)},
        headers=owner_headers,
    )
    assert owner_reporter_change.status_code == 200
    reporter_reporter_change = await client.patch(
        f"/api/tasks/{task_id}",
        json={"reporter_id": str(authenticated_id(owner_headers))},
        headers=member_headers,
    )
    assert reporter_reporter_change.status_code == 200

    self_watching = await client.post(
        f"/api/tasks/{task_id}/watchers", json={}, headers=regular_headers
    )
    assert self_watching.status_code == 200
    stopped_watching = await client.delete(
        f"/api/tasks/{task_id}/watchers/{regular_user_id}", headers=regular_headers
    )
    assert stopped_watching.status_code == 200

    await create_organization(client, foreign_headers, "Foreign")
    foreign_user_id = authenticated_id(foreign_headers)
    foreign_watcher = await client.post(
        f"/api/tasks/{task_id}/watchers",
        json={"user_id": str(foreign_user_id)},
        headers=owner_headers,
    )
    assert foreign_watcher.status_code == 200
    foreign_task_access = await client.get(f"/api/tasks/{task_id}", headers=foreign_headers)
    assert foreign_task_access.status_code == 200


async def test_member_addition_validation_profiles_and_project_idempotency(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    headers = await authenticate(client, user_ids[0])
    outsider_headers = await authenticate(client, user_ids[1])
    email = f"{user_ids[1]}@example.com"
    organization = await create_organization(client, headers, "Members test")
    project = await create_project(client, headers, organization["id"], "Members project")
    org_url = f"/api/organizations/{organization['id']}/members"
    project_url = f"/api/projects/{project['id']}/members"

    for url in (org_url, project_url):
        denied = await client.get(url, headers=outsider_headers)
        assert denied.status_code == 404
        anonymous = await put_member(client, url, json={"email": email})
        assert anonymous.status_code == 401
        invalid = await put_member(client, url, json={"email": ""}, headers=headers)
        assert invalid.status_code == 422
        missing = await put_member(
            client, url, json={"email": "missing@example.com"}, headers=headers
        )
        assert missing.status_code == 422

    foreign = await put_member(client, project_url, json={"email": email}, headers=headers)
    assert foreign.status_code == 422
    added = await put_member(client, org_url, json={"email": email}, headers=headers)
    assert added.status_code == 200
    assert added.json()["user"]["first_name"] == "Test"
    assert added.json()["user"]["last_name"] == "User"
    assert "password_hash" not in added.json()
    member_id = added.json()["user"]["id"]
    before = await client.get(project_url, headers=headers)
    assert member_id not in {item["user"]["id"] for item in before.json()["items"]}
    for _ in range(2):
        result = await put_member(client, project_url, json={"email": email}, headers=headers)
        assert result.status_code == 200
        assert result.json()["user"]["id"] == member_id
    for url in (org_url, project_url):
        result = await client.get(url, headers=headers)
        assert sum(item["user"]["id"] == member_id for item in result.json()["items"]) == 1
        assert all(item["user"]["first_name"] == "Test" for item in result.json()["items"])


async def test_project_list_matches_membership_and_board_access(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner = await authenticate(client, user_ids[0])
    member = await authenticate(client, user_ids[1])
    organization = await create_organization(client, owner, "Membership visibility")
    org_id = organization["id"]
    listing = f"/api/organizations/{org_id}/projects"
    project = await create_project(client, owner, org_id, "Private project")
    project_id = project["id"]
    board_url = f"/api/projects/{project_id}/board"
    assert (await client.get(listing)).status_code == 401
    assert (await client.get(listing, headers=member)).status_code == 404
    added = await put_member(
        client,
        f"/api/organizations/{org_id}/members",
        headers=owner,
        json={"email": f"{user_ids[1]}@example.com"},
    )
    assert added.status_code == 200
    member_id = added.json()["user"]["id"]
    response = await client.get(listing, headers=member)
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert (await client.get(board_url, headers=member)).status_code == 404
    added = await put_member(
        client,
        f"/api/projects/{project_id}/members",
        headers=owner,
        json={"email": f"{user_ids[1]}@example.com"},
    )
    assert added.status_code == 200
    assert [item["id"] for item in (await client.get(listing, headers=member)).json()["items"]] == [
        project_id
    ]
    assert (await client.get(board_url, headers=member)).status_code == 200
    member_project = await create_project(client, owner, org_id, "Member project")
    assert {item["id"] for item in (await client.get(listing, headers=owner)).json()["items"]} == {
        project_id,
        member_project["id"],
    }
    removed = await client.delete(f"/api/projects/{project_id}/members/{member_id}", headers=owner)
    assert removed.status_code == 204
    assert (await client.get(listing, headers=member)).json()["items"] == []
    assert (await client.get(board_url, headers=member)).status_code == 404
    other_org = await create_organization(client, member, "Another organization")
    await create_project(client, member, other_org["id"], "Other project")
    assert len((await client.get(listing, headers=member)).json()["items"]) == 2
    await set_system_admin(owner)
    # Organization deletion must still include projects hidden from the owner's list.
    deleted = await client.request(
        "POST", f"/api/organizations/{org_id}/archive", headers=owner, json={"confirm": True}
    )
    assert deleted.status_code == 200
    assert (await client.get(listing, headers=member)).status_code == 200
    restored = await client.post(f"/api/organizations/{org_id}/restore", headers=owner)
    assert restored.status_code == 200
    assert (await client.get(listing, headers=owner)).json()["items"] == []
    assert (await client.get(listing, headers=member)).json()["items"] == []


async def test_task_links_and_organization_read_only_access(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner = await authenticate(client, user_ids[0])
    reader = await authenticate(client, user_ids[1])
    organization = await create_organization(client, owner, "Linked work")
    org_id = organization["id"]
    assert (
        await put_member(
            client,
            f"/api/organizations/{org_id}/members",
            headers=owner,
            json={"email": f"{user_ids[1]}@example.com"},
        )
    ).status_code == 200
    first_project = await create_project(client, owner, org_id, "Alpha")
    second_project = await create_project(client, owner, org_id, "Beta")
    # A PM in a third project reads both linked projects but cannot edit either.
    management_project = await create_project(client, owner, org_id, "Management")
    await seed_manager(reader, "project", management_project["id"])
    first_status = (
        await client.get(f"/api/projects/{first_project['id']}/statuses", headers=owner)
    ).json()[0]
    second_status = (
        await client.get(f"/api/projects/{second_project['id']}/statuses", headers=owner)
    ).json()[0]
    first_task = (
        await client.post(
            f"/api/projects/{first_project['id']}/tasks",
            headers=owner,
            json={"title": "Source", "status_id": first_status["id"]},
        )
    ).json()
    second_task = (
        await client.post(
            f"/api/projects/{second_project['id']}/tasks",
            headers=owner,
            json={"title": "Target", "status_id": second_status["id"]},
        )
    ).json()

    assert (await client.get(f"/api/tasks/{first_task['id']}", headers=reader)).status_code == 200
    assert (
        await client.get(f"/api/projects/{first_project['id']}/board", headers=reader)
    ).status_code == 200
    assert (
        await client.patch(
            f"/api/tasks/{first_task['id']}",
            headers=reader,
            json={"title": "Forbidden"},
        )
    ).status_code == 403
    found = await client.get(
        f"/api/organizations/{org_id}/tasks/search",
        headers=reader,
        params={"slug": f"  {second_task['slug'].lower()}  "},
    )
    assert found.status_code == 200
    assert [item["id"] for item in found.json()["items"]] == [second_task["id"]]

    denied = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=reader,
        json={"target_task_id": second_task["id"], "relation_type": "blocks"},
    )
    assert denied.status_code == 403
    assert (
        await put_member(
            client,
            f"/api/projects/{second_project['id']}/members",
            headers=owner,
            json={"email": f"{user_ids[1]}@example.com"},
        )
    ).status_code == 200
    created = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=reader,
        json={"target_task_id": second_task["id"], "relation_type": "blocks"},
    )
    assert created.status_code == 201, created.text
    link = created.json()
    assert link["relation_type"] == "blocks"
    reverse = await client.get(f"/api/tasks/{second_task['id']}/links", headers=reader)
    assert reverse.status_code == 200
    assert reverse.json()[0]["relation_type"] == "depends_on"

    repeated = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=reader,
        json={"target_task_id": second_task["id"], "relation_type": "blocks"},
    )
    assert repeated.status_code == 200
    conflict = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=reader,
        json={"target_task_id": second_task["id"], "relation_type": "related"},
    )
    assert conflict.status_code == 409
    self_link = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=reader,
        json={"target_task_id": first_task["id"], "relation_type": "related"},
    )
    assert self_link.status_code == 422

    for task in (first_task, second_task):
        history = (await client.get(f"/api/tasks/{task['id']}/history", headers=reader)).json()[
            "entries"
        ]
        assert sum(item["event_type"] == "task_link_added" for item in history) == 1
    notifications = (await client.get("/api/notifications", headers=owner)).json()
    assert sum(item["event_type"] == "task_link_added" for item in notifications) == 1

    removed = await client.delete(
        f"/api/tasks/{first_task['id']}/links/{link['id']}", headers=reader
    )
    assert removed.status_code == 204
    assert (await client.get(f"/api/tasks/{first_task['id']}/links", headers=reader)).json() == []

    other_org = await create_organization(client, owner, "Other")
    other_project = await create_project(client, owner, other_org["id"], "Other")
    other_status = (
        await client.get(f"/api/projects/{other_project['id']}/statuses", headers=owner)
    ).json()[0]
    other_task = (
        await client.post(
            f"/api/projects/{other_project['id']}/tasks",
            headers=owner,
            json={"title": "Foreign", "status_id": other_status["id"]},
        )
    ).json()
    hidden = await client.post(
        f"/api/tasks/{first_task['id']}/links",
        headers=owner,
        json={"target_task_id": other_task["id"], "relation_type": "related"},
    )
    assert hidden.status_code == 404


async def test_task_link_relative_types_cycles_and_ambiguous_search(
    client: AsyncClient, user_ids: tuple[UUID, UUID]
) -> None:
    owner = await authenticate(client, user_ids[0])
    organization = await create_organization(client, owner, "Relations")
    projects = [
        await create_project(client, owner, organization["id"], name)
        for name in ("Alpha", "Beta", "Gamma", "Delta")
    ]
    tasks = []
    for project in projects:
        status = (
            await client.get(f"/api/projects/{project['id']}/statuses", headers=owner)
        ).json()[0]
        tasks.append(
            (
                await client.post(
                    f"/api/projects/{project['id']}/tasks",
                    headers=owner,
                    json={"title": f"Task {project['name']}", "status_id": status["id"]},
                )
            ).json()
        )

    async def link(source: int, target: int, relation: str = "blocks"):
        response = await client.post(
            f"/api/tasks/{tasks[source]['id']}/links",
            headers=owner,
            json={"target_task_id": tasks[target]["id"], "relation_type": relation},
        )
        assert response.status_code == 201, response.text

    await link(0, 1)
    await link(1, 2)
    await link(2, 0)
    await link(0, 3, "related")

    expected = [
        {"blocks", "depends_on", "related"},
        {"blocks", "depends_on"},
        {"blocks", "depends_on"},
        {"related"},
    ]
    for task, relations in zip(tasks, expected, strict=True):
        response = await client.get(f"/api/tasks/{task['id']}/links", headers=owner)
        assert response.status_code == 200
        assert {item["relation_type"] for item in response.json()} == relations

    twin_projects = [
        await create_project(client, owner, organization["id"], "Twin") for _ in range(2)
    ]
    twin_tasks = []
    for project in twin_projects:
        status = (
            await client.get(f"/api/projects/{project['id']}/statuses", headers=owner)
        ).json()[0]
        twin_tasks.append(
            (
                await client.post(
                    f"/api/projects/{project['id']}/tasks",
                    headers=owner,
                    json={"title": "Duplicate slug", "status_id": status["id"]},
                )
            ).json()
        )
    assert twin_tasks[0]["slug"] == twin_tasks[1]["slug"]
    search_url = f"/api/organizations/{organization['id']}/tasks/search"
    found = await client.get(
        search_url,
        headers=owner,
        params={"slug": f"  {twin_tasks[0]['slug'].lower()}  ", "limit": 20},
    )
    assert {item["id"] for item in found.json()["items"]} == {
        twin_tasks[0]["id"],
        twin_tasks[1]["id"],
    }
    prefix = twin_tasks[0]["slug"].rsplit("-", 1)[0] + "-"
    prefix_found = await client.get(
        search_url,
        headers=owner,
        params={"slug": prefix.lower(), "limit": 20},
    )
    assert {item["id"] for item in prefix_found.json()["items"]} == {
        twin_tasks[0]["id"],
        twin_tasks[1]["id"],
    }
    preserved_link = await client.post(
        f"/api/tasks/{tasks[0]['id']}/links",
        headers=owner,
        json={"target_task_id": twin_tasks[0]["id"], "relation_type": "related"},
    )
    assert preserved_link.status_code == 201
    deleted = await client.request(
        "POST",
        f"/api/projects/{twin_projects[0]['id']}/archive",
        headers=owner,
        json={"confirm": True},
    )
    assert deleted.status_code == 200
    visible = await client.get(
        search_url,
        headers=owner,
        params={"slug": twin_tasks[0]["slug"], "limit": 1},
    )
    assert [item["id"] for item in visible.json()["items"]] == [twin_tasks[1]["id"]]
    # Existing links must not reveal a task after its project is soft-deleted.
    source_links = await client.get(f"/api/tasks/{tasks[0]['id']}/links", headers=owner)
    assert source_links.status_code == 200
    assert twin_tasks[0]["id"] in {item["task"]["id"] for item in source_links.json()}
