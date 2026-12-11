// A first message that opens a new task explicitly, e.g. "新任务，做一份…".
const NEW_TASK = /^\s*(?:新任务|新建任务|建立新任务|开始新任务)\s*[，,：:;；。\s]*([\s\S]+)/;

/**
 * The task name when the message explicitly opens a new task, else null.
 * Only the first sentence becomes the name; the rest stays the instruction.
 */
export function newTaskTitle(text: string): string | null {
  const match = NEW_TASK.exec(text);
  if (!match) return null;
  const raw = match[1];
  const full = raw.replace(/\s+/g, " ").trim();
  const head = raw.split(/[。；;\n]/)[0].replace(/\s+/g, " ").trim();
  const title = head.length >= 4 ? head : full;
  return title.length >= 2 ? title.slice(0, 40) : null;
}
