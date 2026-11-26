import ReactMarkdown, { type Components } from "react-markdown"
import rehypeSanitize from "rehype-sanitize"
import remarkGfm from "remark-gfm"

/**
 * Markdown → React for an agent's **Details** document (contract C5).
 *
 * THIS FILE IS A SECURITY BOUNDARY. Read before editing.
 * ------------------------------------------------------
 * The author is any publisher; the reader is anyone with catalog access. The
 * source is untrusted, which is a stronger case than `Landing/LandingMarkdown`
 * (trusted author, untrusted audience), so this is its own file with its own
 * plugin list rather than a prop on that renderer or on `Chat/MarkdownRenderer`:
 * a plugin added to either of those for their own reasons cannot reach here.
 *
 * NEVER add `rehype-raw` (or any plugin that turns HTML source into elements).
 * Raw HTML is inert twice over: `react-markdown` does not parse it without
 * `rehype-raw`, and `rehype-sanitize` (default GitHub schema) drops the raw
 * nodes on every render, in either plugin order.
 *
 * On top of Landing's shape, C5 asks for three things, all enforced here:
 *   - links: `http:` / `https:` only (`urlTransform` blanks anything else) and
 *     always opened outside the app (`target="_blank"`, no opener, no
 *     referrer); a link whose URL was blanked renders as its text;
 *   - images: never fetched, shown as their alt text (nothing when empty);
 *   - theme: the app's `prose` / `dark:prose-invert`, set by the caller.
 *
 * The `code` / `pre` overrides are duplicated from Landing on purpose: a
 * boundary file should be auditable end to end without following imports.
 */
interface AgentDetailsMarkdownProps {
  content: string
  className?: string
}

/** Every URL that is not plain `http(s)` becomes empty (see `a` below). */
function httpOnly(url: string): string {
  try {
    const { protocol } = new URL(url)
    return protocol === "http:" || protocol === "https:" ? url : ""
  } catch {
    // Relative and fragment URLs have no meaning outside the publisher's
    // repository, and must not navigate inside the app.
    return ""
  }
}

const components: Components = {
  // `node` is dropped: react-markdown passes it to every component and it is
  // not a DOM attribute.
  a({ node: _node, href, children }) {
    if (!href) return <>{children}</>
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
  },
  img({ alt }) {
    if (!alt) return null
    return <span className="italic text-muted-foreground">{alt}</span>
  },
  code({ node: _node, className, children, ...rest }) {
    const isCodeBlock = /language-/.test(className ?? "")

    if (!isCodeBlock) {
      return (
        <code
          className="bg-slate-200 text-slate-800 dark:bg-slate-900 dark:text-slate-100 px-1.5 py-0.5 rounded font-mono text-sm"
          {...rest}
        >
          {children}
        </code>
      )
    }

    return (
      <code
        className="block bg-slate-900 text-slate-100 p-3 rounded-md font-mono text-xs overflow-x-auto border border-slate-700"
        {...rest}
      >
        {children}
      </code>
    )
  },
  pre({ children }) {
    return <div className="not-prose my-2">{children}</div>
  },
  table({ node: _node, children, ...rest }) {
    return (
      <div className="overflow-x-auto">
        <table {...rest}>{children}</table>
      </div>
    )
  },
}

export function AgentDetailsMarkdown({
  content,
  className = "",
}: AgentDetailsMarkdownProps) {
  return (
    <div className={className}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        // Raw HTML must never be enabled on this list. See the file comment.
        rehypePlugins={[rehypeSanitize]}
        urlTransform={httpOnly}
        components={components}
      >
        {content}
      </ReactMarkdown>
    </div>
  )
}
