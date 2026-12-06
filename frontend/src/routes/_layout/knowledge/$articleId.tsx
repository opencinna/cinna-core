import { useQuery } from "@tanstack/react-query"
import { createFileRoute } from "@tanstack/react-router"
import { ArrowLeft } from "lucide-react"
import { useEffect } from "react"

import { ApiError, CapabilitiesService } from "@/client"
import NotFound from "@/components/Common/NotFound"
import { QueryErrorAlert } from "@/components/Common/QueryErrorAlert"
import {
  KnowledgeArticleDetailsCard,
  KnowledgeArticleDocumentCard,
} from "@/components/KnowledgeSources/KnowledgeArticleCards"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { useNavigationHistory } from "@/hooks/useNavigationHistory"
import { usePageHeader } from "@/routes/_layout"
import { APP_NAME } from "@/utils"

export const Route = createFileRoute("/_layout/knowledge/$articleId")({
  component: KnowledgeArticleRoute,
  head: () => ({
    meta: [{ title: `Knowledge article - ${APP_NAME}` }],
  }),
})

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

/**
 * S7 — the article a knowledge proposal card points at, read-only. Anyone
 * with access to its source reaches it from web, desktop or mobile; the admin
 * page (`/knowledge-source/$sourceId`) is a different, superuser-only surface.
 */
function KnowledgeArticleRoute() {
  const { articleId } = Route.useParams()
  const { setHeaderContent } = usePageHeader()
  const { goBack } = useNavigationHistory()

  const {
    data: article,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: ["capability-article", articleId],
    queryFn: () =>
      CapabilitiesService.getCapabilityKnowledgeArticle({ articleId }),
    retry: (count, err) => !isNotFound(err) && count < 2,
  })

  useEffect(() => {
    setHeaderContent(
      <div className="flex items-center gap-3 min-w-0">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => goBack("/")}
          className="shrink-0"
          aria-label="Back"
        >
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <div className="min-w-0">
          <h1 className="text-base font-semibold truncate">
            {article?.title || "Knowledge article"}
          </h1>
          {article?.source.name && (
            <p className="text-xs text-muted-foreground truncate">
              {article.source.name}
            </p>
          )}
        </div>
      </div>,
    )
    return () => setHeaderContent(null)
  }, [setHeaderContent, article, goBack])

  if (isError && !article) {
    if (isNotFound(error)) {
      return (
        <NotFound
          inline
          fallbackPath="/"
          title="Article not found"
          message="This article doesn't exist or isn't in a knowledge source you can use."
        />
      )
    }
    return (
      <div className="p-6 md:p-8 overflow-y-auto">
        <div className="mx-auto max-w-6xl space-y-4">
          <QueryErrorAlert
            error={error}
            fallback="Couldn't load this article"
            onRetry={() => refetch()}
          />
        </div>
      </div>
    )
  }

  return (
    <div className="p-6 md:p-8 overflow-y-auto">
      <div className="mx-auto max-w-6xl">
        {/* A detail route, not a card grid: the asymmetric split is the
            host's shape. It starts at xl, not lg: with the sidebar, a 360px
            facts column at 1024 leaves the document the narrower column. */}
        <div className="grid items-start gap-6 xl:grid-cols-[minmax(280px,360px)_1fr]">
          {isLoading || !article ? (
            <>
              <Skeleton className="h-[200px] w-full rounded-xl" />
              <Skeleton className="h-[320px] w-full rounded-xl" />
            </>
          ) : (
            <>
              <KnowledgeArticleDetailsCard article={article} />
              <KnowledgeArticleDocumentCard article={article} />
            </>
          )}
        </div>
      </div>
    </div>
  )
}
