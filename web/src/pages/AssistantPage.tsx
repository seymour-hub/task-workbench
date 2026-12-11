import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  AlertTriangle,
  Bot,
  Check,
  ImagePlus,
  Loader2,
  Lock,
  PanelLeft,
  Plus,
  RefreshCw,
  Send,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type {
  AssistantMessage,
  AssistantRunEvent,
  AssistantSession,
} from "../api/types";
import { cn, timeAgo } from "../lib/format";
import MarkdownLite from "../lib/markdownLite";

const FEISHU = "feishu";
const MAX_IMAGES = 6;
const CHOICE_LABELS: Record<string, string> = {
  once: "同意一次",
  session: "本次会话都同意",
  always: "总是同意",
  deny: "拒绝",
};

type ToolActivity = {
  id: string;
  tool: string;
  preview: string;
  state: "started" | "completed" | "error";
  detail?: string;
};
type Approval = Extract<AssistantRunEvent, { type: "approval" }>;
type Live = {
  sessionId: string | null;
  runId: string | null;
  running: boolean;
  text: string;
  tools: ToolActivity[];
  approval: Approval | null;
  error: string | null;
};
const IDLE: Live = {
  sessionId: null,
  runId: null,
  running: false,
  text: "",
  tools: [],
  approval: null,
  error: null,
};

async function toDataUrl(file: File): Promise<string> {
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  const context = canvas.getContext("2d");
  if (!context) throw new Error("canvas unavailable");
  context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL("image/png");
}

function ToolRow({ tool }: { tool: ToolActivity }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-lg border border-ink-700/60 bg-ink-900/60 text-[12px]">
      <button
        onClick={() => setOpen((value) => !value)}
        disabled={!tool.detail}
        className="flex w-full items-start gap-2 px-2.5 py-1.5 text-left disabled:cursor-default"
      >
        {tool.state === "started" ? (
          <Loader2 size={13} className="mt-0.5 shrink-0 animate-spin text-brand-400" />
        ) : tool.state === "error" ? (
          <AlertTriangle size={13} className="mt-0.5 shrink-0 text-amber-400" />
        ) : (
          <Check size={13} className="mt-0.5 shrink-0 text-emerald-400" />
        )}
        <span className="shrink-0 font-medium text-mist-300">{tool.tool}</span>
        <span className="min-w-0 flex-1 truncate text-mist-500">
          {tool.preview.includes("�")
            ? "命令输出含无法识别的编码，展开查看"
            : tool.preview || (tool.state === "started" ? "执行中…" : "已完成")}
        </span>
      </button>
      {open && tool.detail ? (
        <pre className="max-h-48 overflow-auto border-t border-ink-700/60 px-2.5 py-2 text-[11.5px] leading-5 text-mist-400">
          {tool.detail}
        </pre>
      ) : null}
    </div>
  );
}

function MessageItem({ message }: { message: AssistantMessage }) {
  if (message.role === "tool") {
    return (
      <ToolRow
        tool={{
          id: message.id,
          tool: message.tool || "tool",
          preview: message.text.split("\n")[0],
          state: "completed",
          detail: message.text,
        }}
      />
    );
  }
  if (message.role === "user") {
    return (
      <div className="flex justify-end">
        <div className="max-w-[88%] whitespace-pre-wrap break-words rounded-2xl rounded-br-md border border-brand-500/25 bg-brand-500/20 px-3.5 py-2 text-[13.5px] leading-6 text-mist-100">
          {message.text}
        </div>
      </div>
    );
  }
  return (
    <div className="flex gap-2.5">
      <div className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-brand-400 to-brand-600">
        <Bot size={13} className="text-white" />
      </div>
      <div className="min-w-0 flex-1">
        <MarkdownLite text={message.text} />
      </div>
    </div>
  );
}

export default function AssistantPage() {
  const [params, setParams] = useSearchParams();
  const queryClient = useQueryClient();
  const [activeId, setActiveId] = useState<string | null>(null);
  const [listOpen, setListOpen] = useState(false);
  const [input, setInput] = useState("");
  const [images, setImages] = useState<string[]>([]);
  const [live, setLive] = useState<Live>(IDLE);
  const [optimistic, setOptimistic] = useState<{ sessionId: string; text: string } | null>(null);
  const [streamRun, setStreamRun] = useState<string | null>(null);
  const handled = useRef<Set<string>>(new Set());
  const fresh = useRef<Set<string>>(new Set());
  const activeRef = useRef<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const bottom = useRef<HTMLDivElement>(null);
  activeRef.current = activeId;

  const status = useQuery({
    queryKey: ["assistant", "status"],
    queryFn: api.assistantStatus,
    refetchInterval: 30_000,
    retry: false,
  });
  const sessions = useQuery({
    queryKey: ["assistant", "sessions"],
    queryFn: api.assistantSessions,
    refetchInterval: 8_000,
  });
  const items = sessions.data?.items ?? [];
  const feishu = sessions.data?.feishu ?? null;
  const readonly = activeId === FEISHU;
  const current = items.find((item) => item.session_id === activeId) ?? null;
  const online = status.data?.reachable ?? false;

  const messages = useQuery({
    queryKey: ["assistant", "messages", activeId],
    queryFn: () => api.assistantMessages(activeId as string),
    enabled: !!activeId,
    refetchInterval: readonly ? 15_000 : false,
  });

  // Entry from a task: /assistant?open=<task id> opens (or creates) its conversation.
  const openTaskId = params.get("open");
  useEffect(() => {
    if (!openTaskId) return;
    const next = new URLSearchParams(params);
    next.delete("open");
    setParams(next, { replace: true });
    api
      .assistantCreateSession({ task_id: Number(openTaskId) })
      .then((session) => {
        fresh.current.add(session.session_id);
        setActiveId(session.session_id);
        setListOpen(false);
        return queryClient.invalidateQueries({ queryKey: ["assistant", "sessions"] });
      })
      .catch((error: Error) => toast.error(error.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openTaskId]);

  useEffect(() => {
    if (activeId || !sessions.data) return;
    if (items.length) setActiveId(items[0].session_id);
    else if (feishu) setActiveId(FEISHU);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId, sessions.data]);

  useEffect(() => {
    if (!activeId || activeId === FEISHU || !sessions.data) return;
    // A conversation created a moment ago may not be in the list yet.
    if (fresh.current.has(activeId)) return;
    if (!items.some((item) => item.session_id === activeId)) setActiveId(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions.data]);

  // A run that is still executing when the page opens: follow its progress.
  const runningId = readonly ? null : (current?.active_run_id ?? null);
  useEffect(() => {
    if (!runningId || handled.current.has(runningId) || streamRun === runningId) return;
    handled.current.add(runningId);
    setStreamRun(runningId);
  }, [runningId, streamRun]);

  useEffect(() => {
    if (!streamRun) return;
    const controller = new AbortController();
    setLive((state) =>
      state.runId === streamRun
        ? state
        : { ...IDLE, running: true, runId: streamRun, sessionId: activeRef.current },
    );
    let settled = false;
    let sawDone = false;
    (async () => {
      try {
        const response = await fetch(`/api/assistant/runs/${streamRun}/events`, {
          signal: controller.signal,
          headers: { Accept: "text/event-stream" },
        });
        if (!response.ok || !response.body) {
          throw new Error(`进度连接失败（${response.status}）`);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const chunks = buffer.split("\n\n");
          buffer = chunks.pop() ?? "";
          for (const chunk of chunks) {
            for (const line of chunk.split("\n")) {
              if (!line.startsWith("data:")) continue;
              const event = JSON.parse(line.slice(5).trim()) as AssistantRunEvent;
              if (event.type === "delta") {
                setLive((state) => ({ ...state, text: state.text + event.text }));
              } else if (event.type === "tool") {
                setLive((state) => {
                  const index = state.tools.findIndex((tool) => tool.id === event.id);
                  const tools =
                    index >= 0
                      ? state.tools.map((tool, position) =>
                          position === index ? { ...tool, ...event } : tool,
                        )
                    : [...state.tools, { ...event, preview: event.preview }];
                  return { ...state, tools };
                });
              } else if (event.type === "approval") {
                setLive((state) => ({ ...state, approval: event }));
              } else if (event.type === "error") {
                setLive((state) => ({
                  ...state,
                  error: event.message || "执行出错",
                }));
              } else if (event.type === "done") {
                sawDone = true;
              }
            }
          }
        }
      } catch (error) {
        const aborted = error instanceof DOMException && error.name === "AbortError";
        if (!aborted) {
          settled = true;
          setLive((state) => ({
            ...state,
            running: false,
            error: error instanceof Error ? error.message : "进度连接中断",
          }));
        }
      } finally {
        if (!settled) {
          settled = true;
          setLive((state) => ({ ...state, running: false }));
        }
        setStreamRun(null);
        const sessionId = activeRef.current;
        if (sawDone) setLive(IDLE);
        if (sessionId) {
          await queryClient.invalidateQueries({ queryKey: ["assistant", "messages", sessionId] });
        }
        setOptimistic(null);
        void queryClient.invalidateQueries({ queryKey: ["assistant", "sessions"] });
        void queryClient.invalidateQueries({ queryKey: ["tasks"] });
      }
    })();
    return () => {
      // Interrupted by navigation, not by the run ending: let it be followed again.
      if (!settled) handled.current.delete(streamRun);
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [streamRun]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
  }, [messages.data?.items.length, live.text, live.tools.length, activeId]);

  const addImages = async (files: File[]) => {
    const room = MAX_IMAGES - images.length;
    if (files.length > room) toast.info(`一次最多发送 ${MAX_IMAGES} 张图片`);
    for (const file of files.slice(0, Math.max(0, room))) {
      try {
        const url = await toDataUrl(file);
        if (url.length > 7_500_000) {
          toast.error(`图片 ${file.name} 过大`);
          continue;
        }
        setImages((currentImages) =>
          currentImages.length >= MAX_IMAGES ? currentImages : [...currentImages, url],
        );
      } catch {
        toast.error(`图片 ${file.name} 无法读取`);
      }
    }
  };

  const send = async () => {
    const sessionId = activeId;
    const text = input.trim();
    if (!sessionId || readonly || !online) return;
    if (!text && !images.length) return;
    if (live.running && live.sessionId === sessionId) {
      toast.info("上一条还在执行，请等它结束或先停止");
      return;
    }
    const attached = images;
    setInput("");
    setImages([]);
    try {
      const run = await api.assistantSend(sessionId, {
        text: text || "请看这张图。",
        images: attached,
      });
      handled.current.add(run.run_id);
      setOptimistic({ sessionId, text: text || "请看这张图。" });
      setLive({ ...IDLE, running: true, runId: run.run_id, sessionId });
      setStreamRun(run.run_id);
      void queryClient.refetchQueries({ queryKey: ["assistant", "messages", sessionId] });
      void queryClient.invalidateQueries({ queryKey: ["assistant", "sessions"] });
    } catch (error) {
      toast.error((error as Error).message);
      setInput(text);
      setImages(attached);
    }
  };

  const newChat = async () => {
    try {
      const session = await api.assistantCreateSession({});
      fresh.current.add(session.session_id);
      setActiveId(session.session_id);
      setListOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["assistant", "sessions"] });
    } catch (error) {
      toast.error((error as Error).message);
    }
  };

  const removeSession = async (session: AssistantSession) => {
    if (!window.confirm("删除这个临时对话？")) return;
    try {
      await api.assistantDeleteSession(session.session_id);
      if (activeId === session.session_id) setActiveId(null);
      await queryClient.invalidateQueries({ queryKey: ["assistant", "sessions"] });
    } catch (error) {
      toast.error((error as Error).message);
    }
  };

  const stop = async () => {
    if (!live.runId) return;
    try {
      await api.assistantStop(live.runId);
      toast.info("已请求停止");
    } catch (error) {
      toast.error((error as Error).message);
    }
  };

  const approve = async (choice: string) => {
    if (!live.runId) return;
    try {
      await api.assistantApproval(live.runId, {
        choice,
        request_id: live.approval?.request_id ?? null,
      });
      setLive((state) => ({ ...state, approval: null }));
    } catch (error) {
      toast.error((error as Error).message);
    }
  };

  const title = readonly
    ? "飞书长会话"
    : current?.bound
      ? `${current.task_code || ""} ${current.task_title || ""}`.trim()
      : current?.title || "AI 助手";
  const shownLive =
    live.sessionId === activeId && (live.running || live.text || live.tools.length)
      ? live
      : null;
  const executing = !!shownLive?.running;
  const bound = items.filter((item) => item.bound);
  const free = items.filter((item) => !item.bound);

  return (
    <div className="assistant-root relative flex min-h-[480px] gap-3">
      {listOpen ? (
        <div className="fixed inset-0 z-20 bg-black/60 lg:hidden" onClick={() => setListOpen(false)} />
      ) : null}

      <aside
        className={cn(
          "absolute inset-y-0 left-0 z-30 w-[260px] shrink-0 flex-col rounded-2xl border border-ink-700/70 bg-ink-900/95 backdrop-blur lg:static lg:z-auto lg:flex",
          listOpen ? "flex" : "hidden",
        )}
      >
        <div className="flex items-center gap-2 border-b border-ink-700/60 px-3 py-3">
          <p className="flex-1 text-[14px] font-semibold text-mist-100">对话</p>
          <button className="btn-primary h-8 px-2.5 text-[12px]" onClick={() => void newChat()}>
            <Plus size={14} /> 新对话
          </button>
          <button
            className="rounded-lg p-1.5 text-mist-400 hover:bg-ink-750 lg:hidden"
            onClick={() => setListOpen(false)}
          >
            <X size={16} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {sessions.isLoading ? (
            <p className="px-2 py-3 text-[12px] text-mist-500">加载中…</p>
          ) : (
            <>
              {bound.length ? (
                <>
                  <p className="px-2 pb-1 pt-2 text-[11px] uppercase tracking-wide text-mist-500">任务会话</p>
                  {bound.map((item) => (
                    <SessionRow
                      key={item.session_id}
                      item={item}
                      active={item.session_id === activeId}
                      onSelect={() => {
                        setActiveId(item.session_id);
                        setListOpen(false);
                      }}
                    />
                  ))}
                </>
              ) : null}
              {free.length ? (
                <>
                  <p className="px-2 pb-1 pt-3 text-[11px] uppercase tracking-wide text-mist-500">临时对话</p>
                  {free.map((item) => (
                    <SessionRow
                      key={item.session_id}
                      item={item}
                      active={item.session_id === activeId}
                      onSelect={() => {
                        setActiveId(item.session_id);
                        setListOpen(false);
                      }}
                      onDelete={() => void removeSession(item)}
                    />
                  ))}
                </>
              ) : null}
              {feishu ? (
                <>
                  <p className="px-2 pb-1 pt-3 text-[11px] uppercase tracking-wide text-mist-500">飞书</p>
                  <button
                    onClick={() => {
                      setActiveId(FEISHU);
                      setListOpen(false);
                    }}
                    className={cn(
                      "flex w-full items-start gap-2 rounded-xl px-2.5 py-2 text-left transition hover:bg-ink-800",
                      readonly && "bg-ink-800",
                    )}
                  >
                    <Lock size={13} className="mt-1 shrink-0 text-mist-500" />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[13px] text-mist-200">飞书长会话</span>
                      <span className="block text-[11px] text-mist-500">只读镜像 · {feishu.message_count} 条</span>
                    </span>
                  </button>
                </>
              ) : null}
              {!items.length && !feishu ? (
                <p className="px-2 py-3 text-[12px] leading-5 text-mist-500">
                  还没有对话。在任务详情里点「AI 对话」，会为该任务建立专属会话。
                </p>
              ) : null}
            </>
          )}
        </div>
      </aside>

      <section className="flex min-w-0 flex-1 flex-col overflow-hidden rounded-2xl border border-ink-700/70 bg-ink-900/80">
        <header className="flex items-center gap-2 border-b border-ink-700/60 px-3 py-3">
          <button
            className="rounded-lg p-2 text-mist-300 hover:bg-ink-750 lg:hidden"
            onClick={() => setListOpen(true)}
          >
            <PanelLeft size={17} />
          </button>
          <div className="min-w-0 flex-1">
            <p className="truncate text-[14px] font-semibold text-mist-100" title={title}>
              {title}
            </p>
            <p className="text-[11.5px] text-mist-500">
              {readonly
                ? "此会话归飞书，在这里只能查看；要发言请到飞书"
                : executing
                  ? "正在执行，关掉页面任务也会继续"
                  : current?.last_status && ["failed", "lost", "unknown"].includes(current.last_status)
                    ? "上次执行没有正常结束"
                    : "由本机 Hermes 执行，关掉页面任务也会继续"}
            </p>
          </div>
          {executing ? (
            <span className="pill flex items-center gap-1 border border-brand-500/30 bg-brand-500/10 text-brand-300">
              <Loader2 size={11} className="animate-spin" /> 执行中
            </span>
          ) : null}
          {executing ? (
            <button className="btn-ghost h-8 px-2.5 text-[12px]" onClick={() => void stop()}>
              <Square size={12} /> 停止
            </button>
          ) : null}
        </header>

        {status.data && !online ? (
          <div className="flex items-center gap-2 border-b border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[12.5px] text-amber-200">
            <AlertTriangle size={14} className="shrink-0" />
            <span className="flex-1">
              {status.data.key_present
                ? "Hermes 网关未连接（可能正在启动或重启），暂时不能发送"
                : "未找到 Hermes 的 API 密钥，暂时不能发送"}
            </span>
            <button
              className="rounded-lg px-2 py-1 hover:bg-amber-500/20"
              onClick={() => void status.refetch()}
            >
              <RefreshCw size={13} />
            </button>
          </div>
        ) : null}

        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
          {!activeId ? (
            <div className="flex h-full flex-col items-center justify-center gap-3 text-center">
              <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-gradient-to-br from-brand-400 to-brand-600">
                <Bot size={24} className="text-white" />
              </div>
              <p className="text-[14px] font-medium text-mist-100">在工作台里直接给 Hermes 派活</p>
              <p className="max-w-[360px] text-[12.5px] leading-5 text-mist-500">
                每个任务有专属会话，Hermes 会知道任务编号和交付物目录。在任务详情里点「AI 对话」即可开始，或者先开一个临时对话。
              </p>
              <button className="btn-primary mt-1" onClick={() => void newChat()}>
                <Plus size={15} /> 新对话
              </button>
            </div>
          ) : (
            <div className="flex flex-col gap-3">
              {!messages.data ? (
                <p className="text-[12.5px] text-mist-500">
                  {messages.isError ? "消息加载失败，稍后自动重试" : "加载中…"}
                </p>
              ) : !messages.data.items.length && !shownLive && !optimistic ? (
                <p className="py-10 text-center text-[12.5px] text-mist-500">
                  {readonly ? "这个会话还没有消息" : "还没有消息，直接在下面说明要做什么"}
                </p>
              ) : null}
              {(messages.data?.items ?? []).map((message) => (
                <MessageItem key={message.id} message={message} />
              ))}
              {optimistic &&
              optimistic.sessionId === activeId &&
              !(messages.data?.items ?? []).some(
                (message) => message.role === "user" && message.text === optimistic.text,
              ) ? (
                <MessageItem message={{ role: "user", id: "optimistic", text: optimistic.text }} />
              ) : null}
              {shownLive ? (
                <>
                  {shownLive.tools.map((tool) => (
                    <ToolRow key={tool.id} tool={tool} />
                  ))}
                  {shownLive.text ? (
                    <div className="flex gap-2.5">
                      <div className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-brand-400 to-brand-600">
                        <Bot size={13} className="text-white" />
                      </div>
                      <div className="min-w-0 flex-1">
                        <MarkdownLite text={shownLive.text} />
                        {shownLive.running ? (
                          <span className="ml-0.5 inline-block h-3.5 w-[2px] animate-pulse bg-brand-400 align-middle" />
                        ) : null}
                      </div>
                    </div>
                  ) : shownLive.running && !shownLive.approval ? (
                    <p className="flex items-center gap-2 text-[12.5px] text-mist-500">
                      <Loader2 size={13} className="animate-spin" /> Hermes 正在处理…
                    </p>
                  ) : null}
                  {shownLive.approval ? (
                    <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3">
                      <p className="text-[13px] font-medium text-amber-200">Hermes 请求执行一条命令，需要你同意</p>
                      {shownLive.approval.command ? (
                        <pre className="mt-2 max-h-40 overflow-auto rounded-lg bg-ink-900 p-2.5 text-[12px] leading-5 text-mist-200">
                          {shownLive.approval.command}
                        </pre>
                      ) : null}
                      {shownLive.approval.description ? (
                        <p className="mt-2 text-[12.5px] leading-5 text-mist-300">
                          {shownLive.approval.description}
                        </p>
                      ) : null}
                      <div className="mt-3 flex flex-wrap gap-2">
                        {shownLive.approval.choices.map((choice) => (
                          <button
                            key={choice}
                            className={cn(
                              "h-8 rounded-lg px-3 text-[12.5px]",
                              choice === "deny"
                                ? "border border-ink-600 text-mist-200 hover:bg-ink-800"
                                : "bg-brand-500 text-white hover:bg-brand-400",
                            )}
                            onClick={() => void approve(choice)}
                          >
                            {CHOICE_LABELS[choice] || choice}
                          </button>
                        ))}
                      </div>
                    </div>
                  ) : null}
                  {shownLive.error ? (
                    <p className="flex items-center gap-2 text-[12.5px] text-red-400">
                      <AlertTriangle size={13} /> {shownLive.error}
                    </p>
                  ) : null}
                </>
              ) : null}
              <div ref={bottom} />
            </div>
          )}
        </div>

        <div className="border-t border-ink-700/60 p-3">
          {images.length ? (
            <div className="mb-2 flex flex-wrap gap-2">
              {images.map((url, index) => (
                <div key={index} className="relative">
                  <img
                    src={url}
                    alt={`附件 ${index + 1}`}
                    className="h-16 w-16 rounded-lg border border-ink-700 object-cover"
                  />
                  <button
                    className="absolute -right-1.5 -top-1.5 flex h-5 w-5 items-center justify-center rounded-full bg-ink-800 text-mist-200"
                    onClick={() => setImages((current) => current.filter((_, position) => position !== index))}
                  >
                    <X size={11} />
                  </button>
                </div>
              ))}
            </div>
          ) : null}
          <div className="flex items-end gap-2">
            <textarea
              value={input}
              disabled={readonly || !online}
              onChange={(event) => setInput(event.target.value)}
              onPaste={(event) => {
                const files = Array.from(event.clipboardData.items)
                  .filter((item) => item.type.startsWith("image/"))
                  .map((item) => item.getAsFile())
                  .filter((file): file is File => !!file);
                if (files.length) {
                  event.preventDefault();
                  void addImages(files);
                }
              }}
              onKeyDown={(event) => {
                if (
                  event.key === "Enter" &&
                  !event.shiftKey &&
                  !event.nativeEvent.isComposing
                ) {
                  event.preventDefault();
                  void send();
                }
              }}
              rows={Math.min(6, Math.max(1, input.split("\n").length))}
              placeholder={readonly ? "只读会话，不能在这里发言" : "说明要做什么，Enter 发送，Shift+Enter 换行，可直接粘贴截图"}
              className="max-h-40 min-h-[40px] flex-1 resize-none rounded-xl border border-ink-700 bg-ink-850 px-3 py-2.5 text-[13.5px] leading-5 text-mist-100 outline-none placeholder:text-mist-600 focus:border-brand-500/60 disabled:opacity-60"
            />
            <input
              ref={fileInput}
              type="file"
              accept="image/*"
              multiple
              className="hidden"
              onChange={(event) => {
                void addImages(Array.from(event.target.files ?? []));
                event.target.value = "";
              }}
            />
            <button
              className="btn-ghost h-10 w-10 shrink-0 p-0"
              title="添加图片"
              disabled={readonly || !online}
              onClick={() => fileInput.current?.click()}
            >
              <ImagePlus size={17} />
            </button>
            <button
              className="btn-primary h-10 w-10 shrink-0 rounded-xl p-0"
              title="发送"
              disabled={readonly || !online || (!input.trim() && !images.length)}
              onClick={() => void send()}
            >
              <Send size={16} />
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}

function SessionRow({
  item,
  active,
  onSelect,
  onDelete,
}: {
  item: AssistantSession;
  active: boolean;
  onSelect: () => void;
  onDelete?: () => void;
}) {
  return (
    <div
      className={cn(
        "group flex w-full items-start gap-2 rounded-xl px-2.5 py-2 text-left transition hover:bg-ink-800",
        active && "bg-ink-800",
      )}
    >
      <button onClick={onSelect} className="flex min-w-0 flex-1 items-start gap-2 text-left">
        {item.running ? (
          <Loader2 size={13} className="mt-1 shrink-0 animate-spin text-brand-400" />
        ) : (
          <Bot size={13} className="mt-1 shrink-0 text-mist-500" />
        )}
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[13px] text-mist-200">
            {item.bound ? (
              <>
                <span className="mr-1.5 text-[11px] font-medium text-mist-500">{item.task_code}</span>
                {item.task_title}
              </>
            ) : (
              item.title
            )}
          </span>
          <span className="block text-[11px] text-mist-500">
            {item.running ? "执行中" : item.last_status && ["failed", "lost", "unknown"].includes(item.last_status) ? "上次执行异常" : item.message_count != null ? `${item.message_count} 条` : "新会话"}
            {item.last_activity_at ? ` · ${timeAgo(item.last_activity_at)}` : ""}
          </span>
        </span>
      </button>
      {onDelete ? (
        <button
          className="mt-1 rounded-lg p-1 text-mist-500 opacity-0 transition hover:bg-ink-750 hover:text-red-400 group-hover:opacity-100"
          title="删除临时对话"
          disabled={item.running}
          onClick={onDelete}
        >
          <Trash2 size={13} />
        </button>
      ) : null}
    </div>
  );
}
