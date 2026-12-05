// Run 事件层：SSE 断开后按 run_id/seq 续传，不能重发用户消息、不能重复折叠旧帧。
import { beforeEach, describe, expect, it, vi } from "vitest";

const sseChat = vi.fn();
const sseRun = vi.fn();
const get = vi.fn();

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    api: {
      get: (...a: unknown[]) => get(...a),
      post: vi.fn(() => Promise.resolve({})),
      put: vi.fn(() => Promise.resolve({})),
      del: vi.fn(() => Promise.resolve({})),
      sseChat: (...a: unknown[]) => sseChat(...a),
      sseRun: (...a: unknown[]) => sseRun(...a),
    },
    getTodos: () => Promise.resolve([]),
  };
});

import { useAgentStore } from "./useAgentStore";

beforeEach(() => {
  sseChat.mockReset();
  sseRun.mockReset();
  get.mockReset();
  get.mockResolvedValue([]);
  useAgentStore.setState({ messages: [], busy: false, error: "", sessionId: "s1", todos: [] });
});

function event(type: string, extra: Record<string, unknown> = {}) {
  return { type, ...extra };
}

describe("Run 事件断线续传", () => {
  it("POST 流在 text 后断开：GET 从最后 seq 继续，不重复旧文本", async () => {
    sseChat.mockImplementation(
      (
        _sid: string,
        _msg: string,
        onEvent: (ev: unknown) => void,
        _signal: unknown,
        onRunId: (id: string) => void
      ) => {
        onRunId("r1");
        onEvent(event("session", { session_id: "s1", run_id: "r1", seq: 1 }));
        onEvent(event("text", { text: "A", run_id: "r1", seq: 2 }));
        throw new Error("network");
      }
    );
    sseRun.mockImplementation(
      async (
        _rid: string,
        after: number,
        onEvent: (ev: unknown) => void
      ) => {
        expect(after).toBe(2);
        onEvent(event("text", { text: "B", run_id: "r1", seq: 3 }));
        onEvent(event("done", { stop_reason: "end_turn", run_id: "r1", seq: 4 }));
      }
    );

    await useAgentStore.getState().send("断线重连");
    await vi.waitFor(() => expect(sseRun).toHaveBeenCalledTimes(1), { timeout: 3000 });
    const msg = useAgentStore.getState().messages.find((m) => m.role === "assistant");
    expect(msg?.done).toBe(true);
    expect(msg?.parts.map((p) => (p.type === "text" ? p.text : "")).join("")).toBe("AB");
  });

  it("刷新会话时发现 active run，自动重挂并跟到终态", async () => {
    get.mockImplementation((path: string) => {
      if (path.endsWith("/messages")) return Promise.resolve([]);
      if (path.includes("/api/runs/active")) {
        return Promise.resolve({ run_id: "r2", session_id: "s1", last_seq: 0, status: "running", terminal: false });
      }
      return Promise.resolve([]);
    });
    sseRun.mockImplementation(async (_rid: string, after: number, onEvent: (ev: unknown) => void) => {
      expect(after).toBe(0);
      onEvent(event("text", { text: "resumed", run_id: "r2", seq: 1 }));
      onEvent(event("done", { stop_reason: "end_turn", run_id: "r2", seq: 2 }));
    });

    await useAgentStore.getState().loadSession("s1");
    await vi.waitFor(() => expect(sseRun).toHaveBeenCalledTimes(1), { timeout: 3000 });
    await vi.waitFor(() => {
      const msgs = useAgentStore.getState().messages;
      expect(msgs.some((m) => m.role === "assistant" && m.done)).toBe(true);
    });
    const msg = useAgentStore.getState().messages.find((m) => m.role === "assistant");
    expect(msg?.parts.map((p) => (p.type === "text" ? p.text : "")).join("")).toBe("resumed");
  });
});
