import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  type RenderOptions,
  type RenderResult,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router-dom";

import type { Board, Project, Task } from "../api";

export function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
}

export function renderWithQueryClient(
  ui: ReactElement,
  options?: Omit<RenderOptions, "wrapper">,
): RenderResult {
  const queryClient = createTestQueryClient();
  return render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
    </MemoryRouter>,
    options,
  );
}

export const testProject: Project = {
  id: "project-1",
  organization_id: "organization-1",
  organization_slug: "acme-11111111",
  slug: "product-22222222",
  capabilities: { create_task: true, edit: true, manage_members: true, manage_workflow: true, archive: true },
  name: "Product",
};

export function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    capabilities: { edit: true, comment: true, watch: true, manage_watchers: true },
    id: "task-1",
    project_id: testProject.id,
    status_id: "status-backlog",
    slug: "PRO-1",
    title: "First task",
    description: null,
    created_by: "owner-1",
    reporter_id: "owner-1",
    assignee_id: null,
    reporter: { id: "owner-1", first_name: "Owner", last_name: "User" },
    assignee: null,
    watchers: [],
    story_points: null,
    due_date: null,
    priority: null,
    created_at: "2026-01-01T10:00:00Z",
    updated_at: "2026-01-02T10:00:00Z",
    ...overrides,
  };
}

export function makeBoard(task = makeTask()): Board {
  return {
    project_id: testProject.id,
    columns: [
      {
        status: {
          id: "status-backlog",
          project_id: testProject.id,
          name: "Backlog",
          position: 0,
          is_active: true,
          is_completed: false,
        },
        tasks: [task],
        next_cursor: null,
      },
      {
        status: {
          id: "status-done",
          project_id: testProject.id,
          name: "Done",
          position: 1,
          is_active: true,
          is_completed: true,
        },
        tasks: [],
        next_cursor: null,
      },
    ],
  };
}

export function jsonResponse(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

export function membershipPage(users: { id: string; email?: string; profile?: { user_id?: string; first_name: string; last_name: string }; is_active?: boolean }[]) {
  return { items: users.map(user => ({ user: { id: user.id, first_name: user.profile?.first_name ?? "Test", last_name: user.profile?.last_name ?? "User", is_active: user.is_active ?? true }, role: "member", state: "active" })), next_cursor: null };
}

export function participantPage(users: Parameters<typeof membershipPage>[0]) {
  return { items: membershipPage(users).items.map(item => item.user), next_cursor: null };
}
