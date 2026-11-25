import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { redirect, useNavigate } from "@tanstack/react-router"

import {
  type Body_login_login_access_token as AccessToken,
  LoginService,
  type LoginToken,
  type MfaChallenge,
  type UserPublic,
  type UserRegister,
  UsersService,
} from "@/client"
import { useMfaChallenge } from "@/components/Auth/MfaChallengeContext"
import {
  clearSession,
  getAccessToken,
  isRefreshInconclusive,
  logoutSession,
  setSession,
} from "@/lib/authSession"
import {
  clearLoginScopedDisclaimerAck,
  handlePolicyAwareError,
  persistDetectedLocaleDefaults,
  safeRedirectPath,
} from "@/utils"
import { isLoginRateLimited } from "@/utils/loginThrottle"
import { getTrustedDeviceToken } from "@/utils/trustedDevice"
import useCustomToast from "./useCustomToast"

/**
 * Discriminated-union helper — guards the `kind` literal on the
 * `LoginResponse` (Token | MfaChallenge) returned by `loginAccessToken`
 * and the Google OAuth callback.
 */
const isMfaChallengeResponse = (
  response: LoginToken | MfaChallenge,
): response is MfaChallenge => {
  return (response as MfaChallenge).kind === "mfa_challenge"
}

/**
 * Read a same-origin `?redirect=` target from the current URL, if any.
 * Returns null when absent or unsafe — callers should fall back to "/".
 */
const readRedirectFromUrl = (): string | null => {
  try {
    const params = new URLSearchParams(window.location.search)
    const raw = params.get("redirect")
    if (!raw) return null
    const safe = safeRedirectPath(raw)
    return safe === "/" ? null : safe
  } catch {
    return null
  }
}

/**
 * Navigate to a post-auth target. Uses a full page assign for arbitrary
 * paths (with query strings) so it works regardless of TanStack Router's
 * typed route registry; falls back to "/" for unsafe or missing values.
 */
const navigateToPostAuthTarget = (target: string | null) => {
  if (target && target !== "/") {
    window.location.assign(target)
    return
  }
  window.location.assign("/")
}

/**
 * The status of a failed token probe (`testToken`) means the session is
 * gone: 403 (forged or scoped token), 404 (user deleted), or 401 unless the
 * refresh behind it failed transiently, in which case the cookie session
 * may be alive and clearing `cinna_csrf` would orphan it.
 */
const isSessionRejection = (status: number | undefined): boolean =>
  status === 403 ||
  status === 404 ||
  (status === 401 && !isRefreshInconclusive())

/** Signed in = this tab holds a user access token (restored by S0 on load). */
const isLoggedIn = () => {
  return getAccessToken() !== null
}

interface EnsureSessionValidOptions {
  /**
   * Resolve the account the login form should be pre-filled with. Called only
   * when the redirect to `/login` is about to be thrown, so a signed-in visit
   * pays for no extra request; a failure just leaves the form empty.
   */
  loginEmail?: () => Promise<string | null | undefined>
}

/** Non-empty trimmed string, or undefined. */
const nonEmpty = (value: string | null | undefined): string | undefined => {
  const trimmed = value?.trim()
  return trimmed ? trimmed : undefined
}

/**
 * Validate the local JWT is still accepted by the backend. Use this in a
 * route's `beforeLoad` for public consent/authorize pages that need an
 * authenticated user but live outside the `_layout` guard. On 401/403/404
 * the local token is cleared and a redirect to `/login` is thrown with
 * `?redirect=<returnTo>` so the user lands back on the consent page after
 * re-authenticating instead of being dropped on the dashboard or stuck on
 * a "Could not validate credentials" error. `opts.loginEmail` adds
 * `&email=` (a pre-fill only) to that redirect.
 */
const ensureSessionValid = async (
  returnTo: string,
  opts?: EnsureSessionValidOptions,
): Promise<void> => {
  const loginRedirect = async () => {
    let email: string | undefined
    try {
      email = nonEmpty(await opts?.loginEmail?.())
    } catch {
      email = undefined
    }
    return redirect({
      to: "/login",
      search: email ? { redirect: returnTo, email } : { redirect: returnTo },
    })
  }
  if (!isLoggedIn()) {
    throw await loginRedirect()
  }
  try {
    await LoginService.testToken()
  } catch (error: any) {
    if (isSessionRejection(error?.status)) {
      clearSession()
      throw await loginRedirect()
    }
    throw error
  }
}

/**
 * Clear the local session and send the user to `/login`, preserving the
 * current URL as `?redirect=` so they return here after signing in. Use
 * from page-level error handlers when the session is already dead
 * (e.g. a 401 while sitting on a consent screen).
 */
const redirectToLoginPreservingTarget = (email?: string | null) => {
  clearSession()
  goToLoginPreservingTarget(email)
}

/**
 * "Use another account" on a consent page: end this browser's session on the
 * server first, then go to `/login?redirect=<here>`. Clearing locally alone
 * would loop — the reload restores the same account from the refresh cookie
 * and `/login` sends the person straight back as the same user. `email`, when
 * given, pre-fills the login form (the account this page expects).
 */
const signOutAndReturnHere = async (email?: string | null) => {
  await logoutSession()
  goToLoginPreservingTarget(email)
}

const goToLoginPreservingTarget = (email?: string | null) => {
  const here =
    window.location.pathname + window.location.search + window.location.hash
  const safe = safeRedirectPath(here)
  const prefill = nonEmpty(email)
  const params: string[] = []
  if (safe !== "/") params.push(`redirect=${encodeURIComponent(safe)}`)
  if (prefill) params.push(`email=${encodeURIComponent(prefill)}`)
  window.location.href = params.length ? `/login?${params.join("&")}` : "/login"
}

const useAuth = () => {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { showSuccessToast, showErrorToast } = useCustomToast()
  const { setChallenge } = useMfaChallenge()

  const { data: user } = useQuery<UserPublic | null, Error>({
    queryKey: ["currentUser"],
    queryFn: async () => {
      try {
        const userData = await UsersService.readUserMe()
        // If user is inactive, clear token and redirect to login
        if (userData && !userData.is_active) {
          clearSession()
          navigate({ to: "/login" })
          return null
        }
        return userData
      } catch (error: any) {
        // User not found (404), or a 401 the refresh interceptor could not
        // settle as anything but expired: clear and go to /login. A 401 after
        // a transient refresh failure keeps the cookie session.
        if (
          error?.status === 404 ||
          (error?.status === 401 && !isRefreshInconclusive())
        ) {
          clearSession()
          navigate({ to: "/login" })
        }
        throw error
      }
    },
    enabled: isLoggedIn(),
    retry: (failureCount, error: any) => {
      // Don't retry on 404 or 401 errors
      if (error?.status === 404 || error?.status === 401) {
        return false
      }
      return failureCount < 3
    },
  })

  const signUpMutation = useMutation({
    mutationFn: (data: UserRegister) =>
      UsersService.registerUser({ requestBody: data }),
    onSuccess: () => {
      showSuccessToast("Your account has been created. You can now log in.")
      const target = readRedirectFromUrl()
      navigate({
        to: "/login",
        search: target ? { redirect: target } : undefined,
      })
    },
    onError: handlePolicyAwareError.bind(showErrorToast),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["users"] })
    },
  })

  /**
   * Outcome of the first-factor login step. When `kind === "token"` the
   * caller stores the access token and walks the post-auth redirect
   * chain; when `kind === "mfa_challenge"` the caller stashes the
   * challenge in `MfaChallengeContext` and navigates to `/login/mfa`.
   */
  type LoginOutcome =
    | { kind: "token"; token: LoginToken }
    | { kind: "mfa_challenge"; challenge: MfaChallenge }

  const login = async (data: AccessToken): Promise<LoginOutcome> => {
    const response = await LoginService.loginAccessToken({
      formData: data,
      // "Do not ask on this device" — when a valid token is stored, the
      // backend skips the 2FA challenge and returns a token directly.
      xTrustedDevice: getTrustedDeviceToken() ?? undefined,
      // Opt in to the refresh-cookie session (scripts omit it, bearer only).
      xCinnaWebSession: "1",
    })
    if (isMfaChallengeResponse(response)) {
      return { kind: "mfa_challenge", challenge: response }
    }
    return { kind: "token", token: response }
  }

  const loginMutation = useMutation({
    mutationFn: login,
    onSuccess: (outcome) => {
      const target = readRedirectFromUrl()
      if (outcome.kind === "mfa_challenge") {
        setChallenge(outcome.challenge, target)
        void navigate({ to: "/login/mfa" })
        return
      }
      // The CSRF token is persisted before the full-page assign below; S0
      // restores the session from the cookie on that reload.
      setSession(outcome.token.access_token, outcome.token.csrf_token)
      clearLoginScopedDisclaimerAck()
      // Fire-and-forget: persist browser-detected locale defaults (NULL-only
      // fill server-side). Must not block navigation; errors are swallowed.
      persistDetectedLocaleDefaults()
      navigateToPostAuthTarget(target)
    },
    onError: (error: Error) => {
      // S1: the login page shows the throttle inline; the wire code
      // `rate_limited` must never reach a toast.
      if (isLoginRateLimited(error)) return
      handlePolicyAwareError.call(showErrorToast, error)
    },
  })

  /**
   * S7: end the cookie session (local state is cleared even if the call
   * fails), tell other tabs, then a full load of /login so no React Query
   * cache of this identity survives.
   */
  const logout = () => {
    void logoutSession().finally(() => {
      window.location.assign("/login")
    })
  }

  return {
    signUpMutation,
    loginMutation,
    logout,
    user,
  }
}

export {
  isLoggedIn,
  isSessionRejection,
  ensureSessionValid,
  redirectToLoginPreservingTarget,
  signOutAndReturnHere,
  isMfaChallengeResponse,
  navigateToPostAuthTarget,
}
export default useAuth
