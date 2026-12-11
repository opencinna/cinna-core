import type { Element, Root } from "hast"
import type { Root as MdastRoot, Nodes } from "mdast"
import rehypeSanitize from "rehype-sanitize"
import remarkGfm from "remark-gfm"
import remarkParse from "remark-parse"
import remarkRehype from "remark-rehype"
import { unified } from "unified"

/**
 * The parsing half of `MessageMarkdown.tsx` (read the comment there first).
 * The source is hostile: the page gives this worker a moment and then kills
 * it, so slow input needs no check here. What does is output that outgrows its
 * source, since running out of memory in a worker takes the whole tab down.
 */

/** "ready" once loaded; then the safe tree, or `null` for "show plain text". */
export type MarkdownWorkerMessage = "ready" | { tree: Root | null }

/** Also what React has to draw on the main thread. */
const MAX_NODES = 20_000
/** React and the browser's layout recurse into the tree. */
const MAX_DEPTH = 100
/** Characters in text and attributes; a body is at most 200 KB. */
const MAX_CHARS = 1_000_000

/**
 * Laying out a word this long can freeze the page for seconds, in some scripts
 * and letters; plain text breaks it up. Chinese, Japanese and Korean, written
 * without spaces, are no trouble.
 */
const LONG_WORD = /[^ \t\r\n\u2e80-\u9fff\uac00-\ud7af\uff00-\uff60]{2000}/

/**
 * Layout time grows faster than the length of one block, and mixed scripts
 * (Latin next to Hebrew or Arabic) are the worst case, measured in Chromium:
 * about 300 ms at 10,000 characters of a paragraph, 170 ms at 20,000 of code.
 * A block over its limit is shown as plain text, which splits it up.
 */
const MAX_BLOCK_CHARS = 8_000
const MAX_CODE_BLOCK_CHARS = 20_000

const BLOCK_TAGS = new Set([
  "p",
  "pre",
  "li",
  "td",
  "th",
  "h1",
  "h2",
  "h3",
  "h4",
  "h5",
  "h6",
])

class TooCostly extends Error {}

/** Throws over a cap. Iterative: the tree may be too deep to recurse into. */
function walk<T extends object>(root: T, visit: (node: T) => void) {
  let count = 0
  const stack: [T, number][] = [[root, 0]]
  for (let entry = stack.pop(); entry; entry = stack.pop()) {
    const [node, depth] = entry
    count += 1
    if (count > MAX_NODES || depth > MAX_DEPTH) throw new TooCostly()
    visit(node)
    const children = "children" in node ? (node.children as T[]) : []
    for (const child of children) {
      stack.push([child, depth + 1])
    }
  }
}

/**
 * Before HTML nodes are made, which is where a few KB can become millions:
 * every row is padded to its table's width, and every reference gets a copy
 * of its definition's address and title.
 */
function remarkCaps() {
  return (tree: MdastRoot) => {
    let cells = 0
    let references = 0
    let longestDefinition = 0
    walk<Nodes>(tree, (node) => {
      if (node.type === "table") {
        cells += node.children.length * (node.align?.length ?? 0)
      } else if (
        node.type === "linkReference" ||
        node.type === "imageReference"
      ) {
        references += 1
      } else if (node.type === "definition") {
        longestDefinition = Math.max(
          longestDefinition,
          node.url.length + (node.title?.length ?? 0),
        )
      }
    })
    if (cells > MAX_NODES || references * longestDefinition > MAX_CHARS) {
      throw new TooCostly()
    }
  }
}

/** The text a block lays out itself: its own, and its inline children's. */
function blockText(block: Element): string {
  const parts: string[] = []
  const stack: Element["children"] = [...block.children].reverse()
  for (let node = stack.pop(); node; node = stack.pop()) {
    if (node.type === "text") {
      parts.push(node.value)
    } else if (node.type === "element" && !BLOCK_TAGS.has(node.tagName)) {
      stack.push(...[...node.children].reverse())
    }
  }
  return parts.join("")
}

/** The last step: measures the tree that is sent, and slims it for the trip. */
function rehypeCaps() {
  return (tree: Root) => {
    let chars = 0
    walk<Root | Root["children"][number]>(tree, (node) => {
      delete node.position
      if ("value" in node) chars += node.value.length
      if (node.type === "element") {
        for (const value of Object.values(node.properties)) {
          chars += String(value).length
        }
      }
      if (chars > MAX_CHARS) throw new TooCostly()
      if (node.type === "element" && BLOCK_TAGS.has(node.tagName)) {
        const text = blockText(node)
        const limit =
          node.tagName === "pre" ? MAX_CODE_BLOCK_CHARS : MAX_BLOCK_CHARS
        // The words as drawn: the source may hide a long one behind comments.
        if (text.length > limit || LONG_WORD.test(text)) throw new TooCostly()
      }
    })
  }
}

const processor = unified()
  .use(remarkParse)
  .use(remarkGfm)
  .use(remarkCaps)
  .use(remarkRehype)
  // Nothing that adds to the tree may come after this.
  .use(rehypeSanitize)
  .use(rehypeCaps)
  .freeze()

function toTree(content: string): Root | null {
  if (LONG_WORD.test(content)) return null
  try {
    return processor.runSync(processor.parse(content))
  } catch {
    // Over a cap, or so deeply nested that the parser's stack ran out.
    return null
  }
}

function post(message: MarkdownWorkerMessage) {
  self.postMessage(message)
}

self.onmessage = (event: MessageEvent<string>) => {
  post({ tree: toTree(event.data) })
}
post("ready")
