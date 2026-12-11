import type { Root } from "hast"
import { type Components, toJsxRuntime } from "hast-util-to-jsx-runtime"
import {
  createContext,
  memo,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react"
import { Fragment, jsx, jsxs } from "react/jsx-runtime"
import { ErrorBoundary } from "react-error-boundary"

import { Skeleton } from "@/components/ui/skeleton"
import type { MarkdownWorkerMessage } from "./messageMarkdown.worker"

/**
 * Markdown → React for the body of a message another person sent.
 *
 * THIS FILE IS A SECURITY BOUNDARY. Read before editing.
 * ------------------------------------------------------
 * Anyone with an account can write the source, and the reader did not ask for
 * it. So this is its own file with its own plugin list, not a prop on
 * `Chat/MarkdownRenderer` or `AgentDetails/AgentDetailsMarkdown`: a plugin
 * added to either of those for their own reasons cannot reach here.
 *
 *   - Raw HTML is inert. NEVER add `rehype-raw` (or any plugin that turns HTML
 *     source into elements) to `messageMarkdown.worker.ts`; `rehype-sanitize`
 *     is its last step and drops raw nodes as well.
 *   - Nothing loads by being read. An image becomes a link: a fetched image
 *     would tell the sender the message was opened, and from where.
 *   - Links are `http:` / `https:` only, resolved to an absolute address so a
 *     URL like `https:settings` cannot point into the app, and open outside it
 *     with no opener and no referrer. Anything else renders as its text.
 *   - A body built to freeze or crash the parser is shown as plain text. It is
 *     parsed in a worker that is killed when it takes too long, and that sends
 *     back only a tree small enough to draw. NEVER parse a body here.
 */

/** An absolute http(s) URL, or empty. */
function httpOnly(url: unknown): string {
  if (typeof url !== "string") return ""
  try {
    const { protocol, href } = new URL(url)
    return protocol === "http:" || protocol === "https:" ? href : ""
  } catch {
    return ""
  }
}

const InsideLink = createContext(false)

function OutsideLink({
  href,
  children,
}: {
  href: string
  children: React.ReactNode
}) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="underline break-words"
    >
      {children}
    </a>
  )
}

/** An image, never fetched: a link to it, or its text inside another link. */
function ImageLink({ src, alt }: { src: string; alt?: string }) {
  const insideLink = useContext(InsideLink)
  const text = alt || src
  if (!text) return null
  if (!src || insideLink) return <>{text}</>
  return <OutsideLink href={src}>{text}</OutsideLink>
}

const components: Components = {
  a({ href, children }) {
    const url = httpOnly(href)
    if (!url) return <>{children}</>
    return (
      <InsideLink.Provider value={true}>
        <OutsideLink href={url}>{children}</OutsideLink>
      </InsideLink.Provider>
    )
  },
  img({ src, alt }) {
    return <ImageLink src={httpOnly(src)} alt={alt} />
  },
  code({ children }) {
    return (
      <code className="bg-slate-200 text-slate-800 dark:bg-slate-900 dark:text-slate-100 px-1.5 py-0.5 rounded font-mono text-sm break-words">
        {children}
      </code>
    )
  },
  pre({ children }) {
    return (
      <pre className="not-prose my-2 overflow-x-auto rounded-md border border-slate-700 bg-slate-900 p-3 font-mono text-slate-100 [&_code]:bg-transparent [&_code]:p-0 [&_code]:text-xs [&_code]:text-slate-100">
        {children}
      </pre>
    )
  },
  table({ children }) {
    return (
      <div className="overflow-x-auto">
        <table>{children}</table>
      </div>
    )
  },
}

/**
 * Laying out one block grows faster than its length (Latin next to Hebrew is
 * the worst), so plain text is many blocks of bounded length. Each is skipped
 * by layout until it is near the screen.
 */
const PLAIN_BLOCK_CHARS = 1_000

/** Pieces of at most `PLAIN_BLOCK_CHARS`, cut at a line break when there is one. */
function plainBlocks(content: string): string[] {
  const blocks: string[] = []
  let start = 0
  while (start < content.length) {
    const end = start + PLAIN_BLOCK_CHARS
    if (end >= content.length) {
      blocks.push(content.slice(start))
      break
    }
    const lineBreak = content.lastIndexOf("\n", end)
    if (lineBreak > start) {
      // The break between two blocks stands in for the line break.
      blocks.push(content.slice(start, lineBreak))
      start = lineBreak + 1
    } else {
      blocks.push(content.slice(start, end))
      start = end
    }
  }
  return blocks
}

function PlainText({ content }: { content: string }) {
  const blocks = useMemo(() => plainBlocks(content), [content])
  return (
    <div className="break-words">
      {blocks.map((block, index) => (
        <div
          key={index}
          className="whitespace-pre-wrap [content-visibility:auto] [contain-intrinsic-size:auto_14rem]"
        >
          {block}
        </div>
      ))}
    </div>
  )
}

/** The worker's code is a file to fetch, so loading has its own, longer limit. */
const LOAD_TIMEOUT_MS = 10_000
const PARSE_TIMEOUT_MS = 2_000

/** The safe tree of a body; `null` is "show plain text", `undefined` "wait". */
function useMarkdownTree(content: string): Root | null | undefined {
  const [parsed, setParsed] = useState<{ content: string; tree: Root | null }>()

  useEffect(() => {
    let worker: Worker | undefined
    let timer: ReturnType<typeof setTimeout> | undefined
    const stop = () => {
      clearTimeout(timer)
      worker?.terminate()
    }
    const finish = (tree: Root | null) => {
      stop()
      setParsed({ content, tree })
    }
    const giveUp = () => finish(null)

    const start = () => {
      try {
        worker = new Worker(
          new URL("./messageMarkdown.worker.ts", import.meta.url),
          { type: "module" },
        )
      } catch {
        giveUp()
        return
      }
      timer = setTimeout(giveUp, LOAD_TIMEOUT_MS)
      worker.onerror = giveUp
      worker.onmessageerror = giveUp
      worker.onmessage = ({ data }: MessageEvent<MarkdownWorkerMessage>) => {
        if (data !== "ready") {
          finish(data.tree)
          return
        }
        clearTimeout(timer)
        timer = setTimeout(giveUp, PARSE_TIMEOUT_MS)
        worker?.postMessage(content)
      }
    }
    // Not at once: StrictMode's trial run would fetch a worker and drop it.
    timer = setTimeout(start)
    return stop
  }, [content])

  return parsed?.content === content ? parsed.tree : undefined
}

function MarkdownTree({ tree }: { tree: Root }) {
  return useMemo(
    () =>
      toJsxRuntime(tree, {
        Fragment,
        jsx,
        jsxs,
        components,
        ignoreInvalidStyle: true,
      }),
    [tree],
  )
}

interface MessageMarkdownProps {
  content: string
  className?: string
}

/** Memoised: typing a reply must not draw a 200 KB body again. */
export const MessageMarkdown = memo(function MessageMarkdown({
  content,
  className,
}: MessageMarkdownProps) {
  const tree = useMarkdownTree(content)

  return (
    <div className={className} aria-busy={tree === undefined}>
      {tree === undefined ? (
        <div className="space-y-3">
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-4 w-2/3" />
        </div>
      ) : tree === null ? (
        <PlainText content={content} />
      ) : (
        <ErrorBoundary
          fallback={<PlainText content={content} />}
          resetKeys={[tree]}
        >
          <MarkdownTree tree={tree} />
        </ErrorBoundary>
      )}
    </div>
  )
})
