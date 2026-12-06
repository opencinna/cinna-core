import { FileText, Info } from "lucide-react"
import type { ReactNode } from "react"

import type { CapabilityKnowledgeArticlePublic } from "@/client"
import { MarkdownRenderer } from "@/components/Chat/MarkdownRenderer"
import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { splitSkillFrontmatter } from "@/utils/skills"

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </>
  )
}

/** S7 left card: where the article lives and how it is tagged. */
export function KnowledgeArticleDetailsCard({
  article,
}: {
  article: CapabilityKnowledgeArticlePublic
}) {
  const tags = article.tags ?? []
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <Info className="h-5 w-5 shrink-0" />
          Details
        </CardTitle>
        <CardDescription className="break-words">
          {article.description ||
            `From the ${article.source.name} knowledge source.`}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <dl className="grid grid-cols-[5rem_1fr] gap-x-2 gap-y-1.5 text-sm">
          {/* The source page is admin-only, so the name is plain text. */}
          <Fact label="Source">
            <span className="break-words">{article.source.name}</span>
          </Fact>
          {tags.length > 0 && (
            <Fact label="Tags">
              <span className="flex flex-wrap gap-1">
                {tags.map((tag) => (
                  <Badge key={tag} variant="outline" className="h-5">
                    {tag}
                  </Badge>
                ))}
              </span>
            </Fact>
          )}
          <Fact label="File">
            <span className="font-mono text-xs break-all">
              {article.file_path}
            </span>
          </Fact>
        </dl>
      </CardContent>
    </Card>
  )
}

/**
 * S7 right card: the whole article, rendered. Sources are superuser-managed,
 * so the shared chat renderer is the right one here (not an untrusted author).
 */
export function KnowledgeArticleDocumentCard({
  article,
}: {
  article: CapabilityKnowledgeArticlePublic
}) {
  const fileName = article.file_path.split("/").pop() || "Article"
  const body = splitSkillFrontmatter(article.content).body
  return (
    <Card className="min-w-0">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 min-w-0">
          <FileText className="h-5 w-5 shrink-0" />
          <span className="truncate">{fileName}</span>
        </CardTitle>
        <CardDescription>The article as agents read it.</CardDescription>
      </CardHeader>
      <CardContent className="min-w-0">
        {body.trim() ? (
          <div className="min-w-0 overflow-x-auto">
            <MarkdownRenderer
              content={body}
              refCards={false}
              className="prose prose-sm dark:prose-invert max-w-none break-words"
            />
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            This article has no content.
          </p>
        )}
      </CardContent>
    </Card>
  )
}
