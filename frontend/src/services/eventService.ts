/**
 * EventService - WebSocket client for real-time event communication
 *
 * Provides a singleton Socket.IO client that connects to the backend
 * WebSocket server for real-time event updates.
 */

import { io, Socket } from "socket.io-client"

// Event types matching backend EventType
export const EventTypes = {
  // Session events
  SESSION_CREATED: "session_created",
  SESSION_UPDATED: "session_updated",
  SESSION_DELETED: "session_deleted",

  // Message events
  MESSAGE_CREATED: "message_created",
  MESSAGE_UPDATED: "message_updated",
  MESSAGE_DELETED: "message_deleted",

  // Activity events
  ACTIVITY_CREATED: "activity_created",
  ACTIVITY_UPDATED: "activity_updated",
  ACTIVITY_DELETED: "activity_deleted",

  // Agent events
  AGENT_CREATED: "agent_created",
  AGENT_UPDATED: "agent_updated",
  AGENT_DELETED: "agent_deleted",

  // Environment events
  ENVIRONMENT_ACTIVATING: "environment_activating",
  ENVIRONMENT_ACTIVATED: "environment_activated",
  ENVIRONMENT_ACTIVATION_FAILED: "environment_activation_failed",
  ENVIRONMENT_SUSPENDED: "environment_suspended",
  ENVIRONMENT_STATUS_CHANGED: "environment_status_changed",
  ENVIRONMENT_CRITICAL_STATE_CHANGED: "environment_critical_state_changed",

  // Streaming events
  STREAM_STARTED: "stream_started",
  STREAM_COMPLETED: "stream_completed",
  STREAM_ERROR: "stream_error",

  // Session streaming status change (DB-based, emitted on interaction_status change)
  SESSION_INTERACTION_STATUS_CHANGED: "session_interaction_status_changed",

  // Session state events
  SESSION_STATE_UPDATED: "session_state_updated",  // Agent declared session outcome

  // To-do progress events (from TodoWrite tool)
  TODO_LIST_UPDATED: "todo_list_updated",    // Session-level to-do update
  TASK_TODO_UPDATED: "task_todo_updated",    // Task-level to-do update

  // Task lifecycle events
  TASK_CREATED: "task_created",
  TASK_UPDATED: "task_updated",
  TASK_STATUS_UPDATED: "task_status_changed",

  // Task collaboration events
  // Note: TASK_STATUS_CHANGED is an alias for TASK_STATUS_UPDATED (same wire value).
  // Prefer TASK_STATUS_CHANGED for new code. TASK_STATUS_UPDATED kept for back-compat.
  TASK_COMMENT_ADDED: "task_comment_added",
  TASK_STATUS_CHANGED: "task_status_changed",
  TASK_ATTACHMENT_ADDED: "task_attachment_added",
  SUBTASK_COMPLETED: "subtask_completed",
  TASK_SUBTASK_CREATED: "task_subtask_created",

  // Agent status events
  AGENT_STATUS_UPDATED: "agent_status_updated",

  // CLI commands refreshed (env→backend cache of /run:* slash commands)
  CLI_COMMANDS_UPDATED: "cli_commands_updated",

  // Agent REST API build/run status change (cinna_api)
  AGENT_API_STATUS_CHANGED: "agent_api_status_changed",

  // Plugin sync warning — one or more plugins failed to install on env
  // start/rebuild (non-blocking). Drives the amber banner on the plugins tab.
  PLUGIN_SYNC_WARNING: "plugin_sync_warning",

  // Bundle / install events (Phase 2 — Agent Bundles & Installs)
  BUNDLE_PUBLISHED: "bundle_published",                    // New revision published
  INSTALL_UPDATE_AVAILABLE: "install_update_available",    // Pending update on install
  INSTALL_UPDATE_APPLIED: "install_update_applied",        // Apply succeeded
  INSTALL_UPDATE_FAILED: "install_update_failed",          // Apply errored

  // Unified catalog — a new version of an item, or a grant change reaching
  // the caller. Meta carries `{kind, uuid}`; both invalidate catalog reads.
  CATALOG_UPDATED: "catalog.updated",
  CATALOG_GRANTED: "catalog.granted",

  // Install setup gate events (Phase 4 — pre-LLM gate + setup page)
  INSTALL_SETUP_REQUIRED: "install_setup_required",        // Gate blocked an interaction; setup needed
  INSTALL_SETUP_COMPLETED: "install_setup_completed",      // Last placeholder filled; install ready
  PUBLISHER_CREDENTIAL_BROKEN: "publisher_credential_broken", // Publisher credential vanished/unshared

  // Role events (Phase 3 — Roles & agent-user UX)
  USER_ROLE_CHANGED: "user_role_changed",                  // Current user's role changed

  // Agent improvement requests — emitted to the recipient (agent owner) room.
  // Drive live invalidation of the Configuration-tab card.
  IMPROVEMENT_REQUEST_CREATED: "improvement_request_created",
  IMPROVEMENT_REQUEST_UPDATED: "improvement_request_updated",

  // Per-user AI key provisioning — emitted to the acting admin's room on every
  // status step of an interactive mint (grant / retry / rotate). Drives the
  // keys list and the provision dialog's live result step.
  AI_KEY_PROVISIONING_UPDATED: "ai_key_provisioning_updated",

  // Capability discovery — a building agent's addon proposal changed state or
  // install progress. Meta carries `{proposal}` (CapabilityProposalPublic).
  CAPABILITY_PROPOSAL_UPDATED: "capability_proposal_updated",

  // Person-to-person messages (the Messages page). Not the session MESSAGE_*
  // events above. Meta carries `{message_id}`; `model_id` is null.
  USER_MESSAGE_RECEIVED: "user_message_received",
  USER_MESSAGE_UPDATED: "user_message_updated",

  // A message draft an agent or the CLI prepared for the owner's approval was
  // created or changed (edited, sent, declined, expired). Meta carries
  // `{draft_id, session_id, status}`, never content.
  USER_MESSAGE_DRAFT_CREATED: "user_message_draft_created",
  USER_MESSAGE_DRAFT_UPDATED: "user_message_draft_updated",

  // Generic notification
  NOTIFICATION: "notification",
} as const

export type EventType = (typeof EventTypes)[keyof typeof EventTypes]

// Event structure matching backend EventPublic
export interface EventData {
  type: string
  model_id?: string
  text_content?: string
  meta?: Record<string, any>
  user_id?: string
  timestamp: string
}

// Event handler callback type
export type EventHandler = (event: EventData) => void

// Event subscription
interface EventSubscription {
  eventType: string | "*" // "*" means subscribe to all events
  handler: EventHandler
  id: string
}

// Connection status
export type ConnectionStatus = "connected" | "connecting" | "disconnected"

// Connection status listener
export type ConnectionStatusListener = (status: ConnectionStatus) => void

/** Returns the JWT the socket authenticates with; may refresh it first. */
type TokenProvider = () => string | null | Promise<string | null>

class EventServiceClass {
  private socket: Socket | null = null
  private subscriptions: Map<string, EventSubscription> = new Map()
  private activeRooms: Set<string> = new Set()
  private isConnecting = false
  private reconnectDelay = 1000 // Start with 1 second
  private statusListeners: Set<ConnectionStatusListener> = new Set()
  private currentStatus: ConnectionStatus = "disconnected"
  // Remember the token provider so ensureConnected() (and window-event
  // recovery nudges) can re-create the socket if it was torn down.
  private tokenProvider: TokenProvider | null = null
  // Guard so window listeners are only registered once.
  private windowListenersBound = false

  /**
   * Initialize the WebSocket connection.
   *
   * @param getToken - Returns the JWT to authenticate the socket with. The
   *   server derives the identity from this token alone (it ignores any
   *   client-supplied user id), so it must be a real signed token: the user's
   *   `access_token`, or a webapp-viewer share token. It is a *function*, not
   *   a string, because socket.io re-invokes `auth` on every reconnect — a
   *   captured string would keep replaying a token that has since been
   *   refreshed or expired. It may be async, so a user token close to its
   *   15 min expiry is refreshed before a reconnect sends it.
   */
  connect(getToken: TokenProvider): void {
    this.tokenProvider = getToken
    this.bindWindowListeners()

    if (this.socket?.connected || this.isConnecting) {
      console.log("[EventService] Already connected or connecting")
      return
    }

    // A socket may already exist but be disconnected (e.g. after the page was
    // backgrounded). Reuse it rather than leaking a second socket.
    if (this.socket && !this.socket.connected) {
      this.isConnecting = true
      this.updateStatus("connecting")
      this.socket.connect()
      return
    }

    this.isConnecting = true
    this.updateStatus("connecting")
    const apiUrl = import.meta.env.VITE_API_URL || "http://localhost:8000"

    console.log("[EventService] Connecting to:", apiUrl, "with path: /ws")

    this.socket = io(apiUrl, {
      path: "/ws",
      transports: ["websocket", "polling"],
      auth: (cb: (data: Record<string, unknown>) => void) => {
        Promise.resolve(getToken())
          .catch(() => null)
          .then((token) => cb({ token: token ?? "" }))
      },
      reconnection: true,
      // Retry forever — after a backend deploy the client must keep trying so
      // it recovers on its own without a full page reload. The degraded-mode
      // banner nudges ensureConnected() while disconnected as a backstop.
      reconnectionAttempts: Infinity,
      reconnectionDelay: this.reconnectDelay,
      reconnectionDelayMax: 30000,
    })

    // Connection event handlers
    this.socket.on("connect", () => {
      console.log("[EventService] Connected, socket ID:", this.socket?.id)
      this.isConnecting = false
      this.reconnectDelay = 1000
      this.updateStatus("connected")

      // Re-subscribe to any active rooms after reconnect
      if (this.activeRooms.size > 0) {
        this.activeRooms.forEach((room) => {
          console.log("[EventService] Re-subscribing to room:", room)
          this.socket?.emit("subscribe", { room }, (response: any) => {
            if (response?.status === "success") {
              console.log(`[EventService] Re-subscribed to room: ${room}`)
            } else {
              console.error(`[EventService] Failed to re-subscribe to room: ${room}`, response)
            }
          })
        })
      }
    })

    this.socket.on("disconnect", (reason) => {
      console.log("[EventService] Disconnected:", reason)
      this.isConnecting = false
      // "io server disconnect" / "io client disconnect" mean socket.io will NOT
      // auto-reconnect. Any other reason means it is actively retrying, so we
      // report "connecting" rather than "disconnected" to avoid flapping the
      // degraded banner during transient blips.
      if (reason === "io server disconnect" || reason === "io client disconnect") {
        this.updateStatus("disconnected")
      } else {
        this.updateStatus("connecting")
      }
    })

    this.socket.on("connect_error", (error) => {
      console.error("[EventService] Connection error:", error)
      this.isConnecting = false
      // With reconnectionAttempts: Infinity, socket.io keeps retrying, so we
      // remain in "connecting" rather than declaring a hard "disconnected".
      this.updateStatus(this.socket?.active ? "connecting" : "disconnected")
    })

    // Listen for events from server
    this.socket.on("event", (data: EventData) => {
      console.log("[EventService] Received event:", data.type, data)
      this.handleEvent(data)
    })

    // Listen for streaming events
    this.socket.on("stream_event", (data: any) => {
      console.log("[EventService] Received stream event:", data.event_type, data)
      // Treat stream_event as a special event type for subscribers
      this.handleStreamEvent(data)
    })

    // Ping/pong for keepalive
    this.socket.on("pong", (data) => {
      console.log("[EventService] Pong received:", data)
    })
  }

  /**
   * Disconnect from WebSocket
   */
  disconnect(): void {
    if (this.socket) {
      console.log("[EventService] Disconnecting...")
      this.socket.disconnect()
      this.socket = null
      this.isConnecting = false
      this.subscriptions.clear()
      this.activeRooms.clear()
      this.updateStatus("disconnected")
    }
  }

  /**
   * Best-effort recovery nudge. Safe to call repeatedly (e.g. on window focus,
   * network online, or from the degraded-mode banner's interval).
   *
   * - Connected/connecting: no-op.
   * - Socket exists but disconnected: reconnect the existing socket.
   * - No socket but a token provider was previously registered: re-create it.
   */
  ensureConnected(): void {
    if (this.socket?.connected || this.isConnecting) {
      return
    }
    if (this.socket) {
      console.log("[EventService] ensureConnected: reconnecting existing socket")
      this.isConnecting = true
      this.updateStatus("connecting")
      this.socket.connect()
      return
    }
    if (this.tokenProvider) {
      console.log("[EventService] ensureConnected: re-creating connection")
      this.connect(this.tokenProvider)
    }
  }

  /**
   * Register window-level listeners that trigger reconnection recovery when the
   * browser regains connectivity or the tab becomes active again. Registered
   * once (guarded) so repeated connect() calls don't stack listeners.
   */
  private bindWindowListeners(): void {
    if (this.windowListenersBound || typeof window === "undefined") {
      return
    }
    this.windowListenersBound = true

    const nudge = () => this.ensureConnected()
    window.addEventListener("online", nudge)
    window.addEventListener("focus", nudge)
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        this.ensureConnected()
      }
    })
  }

  /**
   * Subscribe to specific event type or all events
   * @param eventType - Event type to subscribe to, or "*" for all events
   * @param handler - Callback function to handle the event
   * @returns Subscription ID (use to unsubscribe)
   */
  subscribe(eventType: string | "*", handler: EventHandler): string {
    const id = `${eventType}_${Date.now()}_${Math.random()}`
    this.subscriptions.set(id, { eventType, handler, id })
    console.log(`[EventService] Subscribed to ${eventType}, subscription ID:`, id)
    return id
  }

  /**
   * Unsubscribe from an event
   * @param subscriptionId - ID returned from subscribe()
   */
  unsubscribe(subscriptionId: string): void {
    const subscription = this.subscriptions.get(subscriptionId)
    if (subscription) {
      this.subscriptions.delete(subscriptionId)
      console.log(`[EventService] Unsubscribed from ${subscription.eventType}`)
    }
  }

  /**
   * Subscribe to a specific room
   * @param room - Room name to subscribe to
   */
  async subscribeToRoom(room: string): Promise<void> {
    // Track room regardless of connection state so it gets re-subscribed on reconnect
    this.activeRooms.add(room)

    if (!this.socket?.connected) {
      console.warn("[EventService] Cannot subscribe to room now: not connected (will subscribe on reconnect)")
      return
    }

    // ALWAYS settle: the room is already tracked in activeRooms and will be
    // re-subscribed on reconnect, so a failed/timed-out ack must never block the
    // caller. Resolve (don't reject) on failure — callers treat the WS room as
    // an enhancement, not a requirement.
    return new Promise((resolve) => {
      this.socket?.timeout(5000).emit("subscribe", { room }, (err: any, response: any) => {
        if (err) {
          console.warn(`[EventService] subscribe ack timed out for room: ${room} (tracked, will retry on reconnect)`)
          resolve()
          return
        }
        if (response?.status === "success") {
          console.log(`[EventService] Subscribed to room: ${room}`)
        } else {
          console.warn(`[EventService] Failed to subscribe to room: ${room}`, response)
        }
        resolve()
      })
    })
  }

  /**
   * Unsubscribe from a specific room
   * @param room - Room name to unsubscribe from
   */
  async unsubscribeFromRoom(room: string): Promise<void> {
    this.activeRooms.delete(room)

    if (!this.socket?.connected) {
      console.warn("[EventService] Cannot unsubscribe from room now: not connected")
      return
    }

    // ALWAYS settle (resolve on failure/timeout) — the room was already removed
    // from activeRooms, so it won't be re-subscribed regardless of the ack.
    return new Promise((resolve) => {
      this.socket?.timeout(5000).emit("unsubscribe", { room }, (err: any, response: any) => {
        if (err) {
          console.warn(`[EventService] unsubscribe ack timed out for room: ${room}`)
        } else if (response?.status === "success") {
          console.log(`[EventService] Unsubscribed from room: ${room}`)
        } else {
          console.warn(`[EventService] Failed to unsubscribe from room: ${room}`, response)
        }
        resolve()
      })
    })
  }

  /**
   * Send a ping to check connection
   */
  ping(): void {
    if (this.socket) {
      this.socket.emit("ping")
    }
  }

  /**
   * Send agent usage intent event to backend
   * This signals that the user intends to use a specific agent environment
   * and triggers activation if the environment is suspended
   *
   * @param environmentId - Environment UUID
   * @returns Promise resolving to backend response
   */
  async sendAgentUsageIntent(environmentId: string): Promise<any> {
    if (!this.socket?.connected) {
      console.warn("[EventService] Cannot send agent_usage_intent: not connected")
      return { status: "error", message: "Not connected" }
    }

    // ALWAYS settle. On timeout/error resolve with an error-shaped response
    // rather than rejecting, mirroring the not-connected branch above.
    // NOTE: usage intent now has a dedicated REST path; this WS variant is kept
    // (and hardened) for backward compatibility but should have no callers.
    return new Promise((resolve) => {
      this.socket?.timeout(5000).emit(
        "agent_usage_intent",
        { environment_id: environmentId },
        (err: any, response: any) => {
          if (err) {
            console.warn(`[EventService] agent_usage_intent ack timed out for environment ${environmentId}`)
            resolve({ status: "error", message: "Timed out" })
            return
          }
          if (response?.status === "error") {
            console.warn(`[EventService] agent_usage_intent error:`, response)
          } else {
            console.log(`[EventService] agent_usage_intent sent for environment ${environmentId}, response:`, response)
          }
          resolve(response)
        }
      )
    })
  }

  /**
   * Check if connected
   */
  isConnected(): boolean {
    return this.socket?.connected || false
  }

  /**
   * Get socket ID
   */
  getSocketId(): string | undefined {
    return this.socket?.id
  }

  /**
   * Get current connection status
   */
  getStatus(): ConnectionStatus {
    return this.currentStatus
  }

  /**
   * Subscribe to connection status changes
   * @param listener - Callback function to handle status changes
   * @returns Unsubscribe function
   */
  onStatusChange(listener: ConnectionStatusListener): () => void {
    this.statusListeners.add(listener)
    // Immediately call with current status
    listener(this.currentStatus)

    // Return unsubscribe function
    return () => {
      this.statusListeners.delete(listener)
    }
  }

  /**
   * Update connection status and notify listeners
   */
  private updateStatus(status: ConnectionStatus): void {
    if (this.currentStatus !== status) {
      this.currentStatus = status
      console.log(`[EventService] Status changed to: ${status}`)
      this.statusListeners.forEach((listener) => {
        try {
          listener(status)
        } catch (error) {
          console.error("[EventService] Error in status listener:", error)
        }
      })
    }
  }

  /**
   * Handle incoming event and notify subscribers
   */
  private handleEvent(event: EventData): void {
    // Notify subscribers who are listening to this specific event type
    this.subscriptions.forEach((subscription) => {
      if (subscription.eventType === event.type || subscription.eventType === "*") {
        try {
          subscription.handler(event)
        } catch (error) {
          console.error(`[EventService] Error in event handler for ${event.type}:`, error)
        }
      }
    })
  }

  /**
   * Handle incoming stream event and notify subscribers
   */
  private handleStreamEvent(streamEvent: any): void {
    // Notify subscribers who are listening to "stream_event"
    this.subscriptions.forEach((subscription) => {
      if (subscription.eventType === "stream_event" || subscription.eventType === "*") {
        try {
          subscription.handler(streamEvent)
        } catch (error) {
          console.error(`[EventService] Error in stream event handler:`, error)
        }
      }
    })
  }
}

// Export singleton instance
export const eventService = new EventServiceClass()
