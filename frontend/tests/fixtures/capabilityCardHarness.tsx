import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router"
import { createRoot } from "react-dom/client"
import { Toaster } from "sonner"

import type { MessagePublic } from "@/client"
import { CapabilityProposalsProvider } from "@/components/Chat/CapabilityProposalsProvider"
import { MessageBubble } from "@/components/Chat/MessageBubble"
import { StreamEventRenderer } from "@/components/Chat/StreamEventRenderer"
import type { StreamEvent } from "@/hooks/useSessionStreaming"
import { putCapabilityProposal } from "@/utils/capabilities"
import "@/index.css"

// The production chat renderers inside the session-level provider. The
// browser test sets `window.__CAPABILITY_HARNESS__` before load and answers
// every API call itself; no login, database or model is involved.
interface HarnessBlock {
  messageId?: string
  isLive?: boolean
  toolName?: string
  calls: Array<{ ref: string; reason: string }>
}
interface HarnessConfig {
  dark?: boolean
  provider?: boolean
  blocks: HarnessBlock[]
  messages?: MessagePublic[]
}

const config = (window as unknown as { __CAPABILITY_HARNESS__: HarnessConfig })
  .__CAPABILITY_HARNESS__
if (config.dark) document.documentElement.classList.add("dark")

function Blocks() {
  return (
    <div className="mx-auto max-w-3xl space-y-6 p-6">
      {config.blocks.map((block, i) => {
        const events: StreamEvent[] = block.calls.map((call, j) => ({
          type: "tool",
          content: "",
          event_seq: j,
          tool_name: block.toolName || "mcp__cinna__capabilities_propose",
          metadata: { tool_input: { ref: call.ref, reason: call.reason } },
        })) as StreamEvent[]
        return (
          <div key={i} data-testid={`message-${i}`}>
            <StreamEventRenderer
              events={events}
              messageId={block.messageId}
              isLive={!!block.isLive}
            />
          </div>
        )
      })}
      {(config.messages ?? []).map((message) => (
        <MessageBubble key={message.id} message={message} />
      ))}
    </div>
  )
}

function Host() {
  return config.provider === false ? (
    <Blocks />
  ) : (
    <CapabilityProposalsProvider sessionId="session-1">
      <Blocks />
    </CapabilityProposalsProvider>
  )
}

const rootRoute = createRootRoute({
  component: () => (
    <>
      <Outlet />
      <Toaster />
    </>
  ),
})
const hostRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: Host,
})
const router = createRouter({ routeTree: rootRoute.addChildren([hostRoute]) })
const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})
// The test plays the socket event: it lands a proposal the way
// `capability_proposal_updated` does.
;(window as unknown as Record<string, unknown>).__PUT_PROPOSAL__ = (
  proposal: Parameters<typeof putCapabilityProposal>[1],
) => putCapabilityProposal(queryClient, proposal)
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={queryClient}>
    <RouterProvider router={router} />
  </QueryClientProvider>,
)
