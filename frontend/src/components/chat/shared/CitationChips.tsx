'use client';

import React, { useId, useState } from 'react';
import { Activity, ChevronRight } from 'lucide-react';

import { cn } from '@/lib/utils';
import { getReferencedCitations, type Citation } from '@/utils/citationParser';
import { parseHighlightedSnippet } from '@/utils/searchHighlight';

export interface CitationChipsProps {
  /** Sources an inline marker in the answer points at. */
  citations: Citation[];
  /** Sources the backend attached that the answer did not cite. */
  uncited?: Citation[];
  diagnosticsTraceId?: string;
  onCitationClick?: (
    citations: Citation[],
    clickedCitation: Citation,
    traceId?: string
  ) => void;
}

/**
 * Stable identity for a cited source. Two chunks of the same document are the
 * same source to a reader, so they collapse onto one row and share one numeral.
 */
export function citationKey(citation: Citation): string {
  return citation.documentId ?? citation.externalReferenceId ?? citation.title;
}

/**
 * Deduplicate citations by source, keeping first-cited order, and hand back the
 * 1-based numbering. The inline superscript markers and the sources list are
 * numbered from this same map so the two can never drift.
 */
export function numberCitations(citations: Citation[]): {
  ordered: Citation[];
  indexByKey: Map<string, number>;
} {
  const ordered: Citation[] = [];
  const indexByKey = new Map<string, number>();

  for (const citation of citations) {
    const key = citationKey(citation);
    if (indexByKey.has(key)) continue;
    ordered.push(citation);
    indexByKey.set(key, ordered.length);
  }

  return { ordered, indexByKey };
}

/**
 * Split the sources attached to an answer into the ones it cited and the ones
 * that were only retrieved.
 *
 * A source is cited when an inline marker the transcript renders points at any
 * passage of it. Every passage of the other documents comes back, in attached
 * order and marked `retrievedOnly`, so no later view presents them as sources
 * of the answer. All passages are kept because the side panel shows each one;
 * the list under the reply reduces them to one row per document itself.
 */
export function partitionCitations(
  content: string,
  citations: Citation[]
): { cited: Citation[]; uncited: Citation[] } {
  const cited = getReferencedCitations(content, citations);
  const citedKeys = new Set(cited.map(citationKey));
  const uncited = citations
    .filter((citation) => !citedKeys.has(citationKey(citation)))
    .map((citation) => ({ ...citation, retrievedOnly: true }));

  return { cited, uncited };
}

function locatorFor(citation: Citation): string | null {
  // Only a real page number renders. Nothing is invented from the score or the
  // chunk index — a fabricated locator is worse than none.
  return typeof citation.pageNumber === 'number'
    ? `p. ${citation.pageNumber}`
    : null;
}

/** Title, page locator when known, and the quoted passage of one source. */
function SourceText({ citation }: { citation: Citation }): React.JSX.Element {
  const locator = locatorFor(citation);
  const title = citation.title || 'Untitled source';
  return (
    <span>
      <span className="block text-[13px] font-medium text-(--nous-fg-1)">
        {locator ? `${title} · ${locator}` : title}
      </span>
      {citation.content && (
        <span
          className="mt-0.5 line-clamp-2 block text-[14px] leading-[1.5] text-(--nous-fg-2)"
          style={{ fontFamily: 'var(--nous-font-body)' }}
        >
          {'“…'}
          {parseHighlightedSnippet(citation.content).map(
            (segment, segmentIndex) =>
              segment.highlighted ? (
                <mark
                  key={segmentIndex}
                  className="rounded-[2px] bg-(--nous-helios-muted) px-px text-(--nous-fg-1)"
                >
                  {segment.text}
                </mark>
              ) : (
                <React.Fragment key={segmentIndex}>
                  {segment.text}
                </React.Fragment>
              )
          )}
          {'…”'}
        </span>
      )}
    </span>
  );
}

// `min-h-11` is the 44px touch target; `content-center` keeps a one-line row
// centred in it.
const ROW_CLASS =
  'grid min-h-11 w-full grid-cols-[22px_1fr] content-center items-baseline gap-3 border-t border-(--nous-border-1) py-2.5 text-left transition-colors hover:bg-(--nous-bg-2) focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40';

/**
 * Sources the backend attached that the answer did not cite. They stay
 * reachable, because hiding retrieved context hides the system's work, but
 * collapsed and without numerals: a numeral belongs to an inline marker, and
 * these sources have none.
 */
function RetrievedNotCited({
  uncited,
  diagnosticsTraceId,
  onCitationClick,
}: {
  uncited: Citation[];
  diagnosticsTraceId?: string;
  onCitationClick?: CitationChipsProps['onCitationClick'];
}): React.JSX.Element {
  const [open, setOpen] = useState(false);
  const listId = useId();
  const { ordered } = numberCitations(uncited);

  return (
    <div>
      {/* Same two-column grid as a source row: the chevron sits in the
          numeral column and the label lines up with the titles. */}
      <button
        type="button"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen((value) => !value)}
        className="grid min-h-11 w-full grid-cols-[22px_1fr] items-center gap-3 border-t border-(--nous-border-1) py-2.5 text-left text-[11px] font-semibold text-(--nous-fg-3) transition-colors hover:bg-(--nous-bg-2) hover:text-(--nous-fg-2) focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40"
      >
        <ChevronRight
          aria-hidden
          className={cn(
            'h-3 w-3 shrink-0 transition-transform duration-150 motion-reduce:transition-none',
            open && 'rotate-90'
          )}
        />
        <span>
          Retrieved, not cited{' '}
          <span className="tabular-nums">({ordered.length})</span>
        </span>
      </button>
      <ul id={listId} hidden={!open} className="m-0 list-none p-0">
        {ordered.map((citation) => (
          <li key={citationKey(citation)}>
            <button
              type="button"
              onClick={() =>
                onCitationClick?.(uncited, citation, diagnosticsTraceId)
              }
              className={ROW_CLASS}
            >
              <span aria-hidden />
              <SourceText citation={citation} />
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * The sources under a committed assistant reply.
 *
 * "Sources" is the numbered list of what the answer cited: one row per
 * distinct cited document, in citation order, carrying the numeral that the
 * inline marker uses, the title, the page locator when known, and the quoted
 * passage. Sources the answer did not cite follow in a collapsed "Retrieved,
 * not cited" group. Relevance percentages live in the retrieval diagnostics
 * view.
 *
 * Shared by the legacy ChatBubble and the assistant-ui message renderer.
 */
export function CitationChips({
  citations,
  uncited = [],
  diagnosticsTraceId,
  onCitationClick,
}: CitationChipsProps): React.JSX.Element | null {
  if (citations.length === 0 && uncited.length === 0) return null;

  const { ordered } = numberCitations(citations);
  const hasCited = ordered.length > 0;

  return (
    <section
      aria-label={hasCited ? 'Sources' : 'Retrieved, not cited'}
      className="mt-5 max-w-[720px]"
    >
      {hasCited && (
        <>
          <div className="mb-1 text-[11px] font-semibold text-(--nous-fg-3)">
            Sources
          </div>
          <ol className="m-0 list-none p-0">
            {ordered.map((citation, index) => (
              <li key={citationKey(citation)}>
                <button
                  type="button"
                  onClick={() =>
                    onCitationClick?.(citations, citation, diagnosticsTraceId)
                  }
                  className={ROW_CLASS}
                >
                  <span className="text-[11px] font-semibold text-(--nous-sol-safe) dark:text-(--nous-helios)">
                    {index + 1}
                  </span>
                  <SourceText citation={citation} />
                </button>
              </li>
            ))}
          </ol>
        </>
      )}
      {uncited.length > 0 && (
        <RetrievedNotCited
          uncited={uncited}
          diagnosticsTraceId={diagnosticsTraceId}
          onCitationClick={onCitationClick}
        />
      )}
      <div className="border-t border-(--nous-border-1)" />
      {diagnosticsTraceId && (
        <div className="flex justify-end">
          <a
            href={`/diagnostics?trace=${encodeURIComponent(diagnosticsTraceId)}`}
            className="mt-1.5 flex items-center gap-1 text-[11px] text-(--nous-fg-3) transition-colors hover:text-(--nous-sol-safe) dark:hover:text-(--nous-helios)"
            title="View retrieval diagnostics"
          >
            <Activity className="h-3 w-3" />
            <span>Retrieval diagnostics</span>
          </a>
        </div>
      )}
    </section>
  );
}
