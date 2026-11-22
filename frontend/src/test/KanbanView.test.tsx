import { participantPage } from "./test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { KanbanView } from "../KanbanView";
import { compactTaskReference, type Project } from "../api";

const project: Project = {
  id: "project-1",
  organization_id: "organization-1",
  organization_slug: "acme-11111111",
  slug: "product-22222222",
  capabilities: { create_task: true, edit: true, manage_members: true, manage_workflow: true, archive: true },
  name: "Product",
};

const board = {
  project_id: project.id,
  columns: [
    {
      status: {
        id: "status-backlog",
        project_id: project.id,
        name: "Backlog",
        position: 0,
        is_active: true,
        is_completed: false,
      },
      tasks: [
        {
          capabilities: { edit: true, comment: true, watch: true },
          id: "task-1",
          project_id: project.id,
          status_id: "status-backlog",
          title: "First task",
          description: null,
          created_by: "user-1",
          reporter_id: "user-1",
          assignee_id: null,
          reporter: { id: "user-1", first_name: "Owner", last_name: "User" },
          assignee: null,
          watchers: [],
          story_points: null,
          due_date: null,
          priority: null,
          slug: "PRO-1",
          created_at: "2026-01-01T10:00:00Z",
          updated_at: "2026-01-02T10:00:00Z",
        },
      ],
      next_cursor: null,
    },
    {
      status: {
        id: "status-done",
        project_id: project.id,
        name: "Done",
        position: 1,
        is_active: true,
        is_completed: false,
      },
      tasks: [],
      next_cursor: null,
    },
  ],
};

function renderView() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <KanbanView
        project={project}
        currentUser={{ id: "user-1", email: "owner@example.com" }}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "clipboard");
  window.localStorage.clear();
});

describe("KanbanView", () => {
  it("renders backend-provided columns and task summaries", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify(board), { status: 200 }),
        ),
    );

    renderView();

    expect(await screen.findByText("Backlog")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Done" })).toBeInTheDocument();
    expect(screen.getByText("First task")).toBeInTheDocument();
    expect(screen.getByText("PRO-1")).toBeInTheDocument();
    expect(screen.getByText("Unassigned")).toBeInTheDocument();
    expect(screen.getByText("Status: Backlog")).toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Status for task-1" }),
    ).not.toBeInTheDocument();
  });

  it("copies the compact short task link from the task identifier", async () => {
    const taskId = "6ba2a85b-9966-44cb-bcc3-4e447d7bd8ce";
    const copyBoard = {
      ...board,
      columns: board.columns.map((column, index) =>
        index === 0
          ? { ...column, tasks: column.tasks.map((task) => ({ ...task, id: taskId })) }
          : column,
      ),
    };
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: string | URL | Request) => {
        const url = String(input);
        if (url.includes("/board?")) return Promise.resolve(new Response(JSON.stringify(copyBoard), { status: 200 }));
        if (url.endsWith(`/tasks/${taskId}`)) return Promise.resolve(new Response(JSON.stringify(copyBoard.columns[0].tasks[0]), { status: 200 }));
        if (url.includes("/comments?")) return Promise.resolve(new Response(JSON.stringify({ comments: [], has_more: false }), { status: 200 }));
        if (url.includes(`/tasks/${taskId}/watchers`)) return Promise.resolve(new Response(JSON.stringify([]), { status: 200 }));
        if (url.includes(`/tasks/${taskId}/participants`)) return Promise.resolve(new Response(JSON.stringify(participantPage([])), { status: 200 }));
        return Promise.resolve(new Response(JSON.stringify({ entries: [], next_cursor: null }), { status: 200 }));
      }),
    );

    renderView();
    await userEvent.click(await screen.findByRole("article", { name: `Open task ${taskId}` }));
    await userEvent.click(await screen.findByRole("button", { name: "PRO-1" }));

    expect(writeText).toHaveBeenCalledWith(
      `${window.location.origin}/t/${compactTaskReference(taskId)}/PRO-1`,
    );
    expect(await screen.findByRole("status")).toHaveTextContent("Task link copied");
  });

  it("updates a task status through the task drawer", async () => {
    const fetchMock = vi.fn(
      (input: string | URL | Request, options?: RequestInit) => {
        const url = String(input);
    if (url.includes("/projects/") && url.includes("/members")) return Promise.resolve(new Response(JSON.stringify({ items: [], next_cursor: null }), { status: 200 }));
    if (url.includes("kind=mention")) return Promise.resolve(new Response(JSON.stringify({ items: [], next_cursor: null }), { status: 200 }));
      if (url.includes("/organizations/") && url.includes("/members")) return Promise.resolve(new Response(JSON.stringify({ items: [], next_cursor: null }), { status: 200 }));
        if (url.includes("/comments?"))
          return Promise.resolve(
            new Response(JSON.stringify({ comments: [], has_more: false }), {
              status: 200,
            }),
          );
        if (url.includes("/board?"))
          return Promise.resolve(
            new Response(JSON.stringify(board), { status: 200 }),
          );
        if (url === "/api/tasks/task-1" && options?.method === "PATCH")
          return Promise.resolve(
            new Response(
              JSON.stringify({
                ...board.columns[0].tasks[0],
                status_id: "status-done",
              }),
              { status: 200 },
            ),
          );
        if (url.includes("/tasks/task-1/history"))
          return Promise.resolve(
            new Response(JSON.stringify({ entries: [], next_cursor: null }), {
              status: 200,
            }),
          );
        if (url.includes("/tasks/task-1/watchers"))
          return Promise.resolve(
            new Response(JSON.stringify([]), { status: 200 }),
          );
        if (url.includes("/tasks/task-1/participants"))
          return Promise.resolve(
            new Response(JSON.stringify(participantPage([])), { status: 200 }),
          );
        if (url === "/api/tasks/task-1")
          return Promise.resolve(
            new Response(JSON.stringify(board.columns[0].tasks[0]), {
              status: 200,
            }),
          );
        return Promise.resolve(
          new Response(JSON.stringify([]), { status: 200 }),
        );
      },
    );
    vi.stubGlobal("fetch", fetchMock);

    renderView();
    await userEvent.click(
      await screen.findByRole("article", { name: "Open task task-1" }),
    );
    await userEvent.selectOptions(
      await screen.findByLabelText("Status"),
      "status-done",
    );

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/tasks/task-1",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ status_id: "status-done" }),
        }),
      ),
    );
  });
});
