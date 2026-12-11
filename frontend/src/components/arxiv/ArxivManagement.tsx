'use client';

import { cn } from '@/lib/utils';
import { api } from '@/services/api-client';
import { useAuthStore } from '@/stores/authStore';
import { AnimatePresence, m, useReducedMotion } from 'framer-motion';
import {
  AlertCircle,
  ArrowRight,
  BarChart3,
  Brain,
  Loader2,
  LogIn,
  Search,
  TrendingUp,
} from 'lucide-react';
import Link from 'next/link';
import React, { useEffect, useMemo, useRef, useState } from 'react';

import { ProgressBar } from './ArxivControls';
import {
  CORE_AI_CATEGORIES,
  ExtractionResult,
  getErrorMessage,
  getArxivTrackingErrorMessage,
  IngestionResult,
  POPULAR_CATEGORIES,
  splitValidAndInvalidPaperIds,
  StatsResult,
  TrackResult,
  ArXivPaper,
} from './arxivTypes';
import { ExtractTab } from './tabs/ExtractTab';
import { IngestTab } from './tabs/IngestTab';
import { StatsTab } from './tabs/StatsTab';
import { TrackingTab } from './tabs/TrackingTab';

type TabId = 'tracking' | 'ingest' | 'extract' | 'stats';

const tabs = [
  { id: 'ingest' as const, label: 'Search & import', icon: Search },
  { id: 'extract' as const, label: 'Extract', icon: Brain },
  { id: 'tracking' as const, label: 'New papers', icon: TrendingUp },
  { id: 'stats' as const, label: 'Statistics', icon: BarChart3 },
] as const;

export default function ArxivManagement() {
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated);
  const isAuthLoading = useAuthStore((state) => state.isLoading);
  const [isTracking, setIsTracking] = useState(false);
  const [isIngesting, setIsIngesting] = useState(false);
  const [isExtracting, setIsExtracting] = useState(false);
  // True until the stats load that starts on mount settles.
  const [isStatsLoading, setIsStatsLoading] = useState(true);
  const [statsError, setStatsError] = useState('');
  const [trackingResult, setTrackingResult] = useState<TrackResult | null>(
    null
  );
  const [stats, setStats] = useState<StatsResult | null>(null);
  const [extractionResult, setExtractionResult] =
    useState<ExtractionResult | null>(null);
  const [progress, setProgress] = useState(0);
  const [message, setMessage] = useState('');
  const [activeTab, setActiveTab] = useState<TabId>('ingest');

  const [selectedCategories, setSelectedCategories] = useState<string[]>([
    'cs.AI',
    'cs.LG',
    'cs.CV',
    'quant-ph',
  ]);
  const [daysBack, setDaysBack] = useState(1);
  const [maxResults, setMaxResults] = useState(50);
  const [updateDatabase, setUpdateDatabase] = useState(true);
  const [extractContentOnIngest, setExtractContentOnIngest] = useState(true);
  const [downloadPdfs, setDownloadPdfs] = useState(false);
  const [useCategoryFilterForSearch, setUseCategoryFilterForSearch] =
    useState(true);

  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<ArXivPaper[] | null>(null);
  const [selectedPaperIds, setSelectedPaperIds] = useState<string[]>([]);
  const [isSearching, setIsSearching] = useState(false);
  const [ingestionResult, setIngestionResult] =
    useState<IngestionResult | null>(null);

  const [extractPaperIds, setExtractPaperIds] = useState('');
  const [extractTopics, setExtractTopics] = useState(true);
  const [extractKeyphrases, setExtractKeyphrases] = useState(true);
  const [extractCitations, setExtractCitations] = useState(true);
  const [extractSummaries, setExtractSummaries] = useState(true);
  const [updateKG, setUpdateKG] = useState(true);
  const [extractEntities, setExtractEntities] = useState(true);

  const reduce = useReducedMotion();

  const parsedPaperIdState = useMemo(
    () => splitValidAndInvalidPaperIds(extractPaperIds),
    [extractPaperIds]
  );
  const parsedExtractIds = parsedPaperIdState.validIds;
  const invalidExtractIds = parsedPaperIdState.invalidIds;
  const isAnyOperationRunning =
    isTracking || isSearching || isIngesting || isExtracting;
  const canSelectAllResults = Boolean(
    searchResults && selectedPaperIds.length < searchResults.length
  );
  const hasMessageError = message.startsWith('ERROR:');
  const isGuest = !isAuthenticated && !isAuthLoading;
  const hasExtractionFeaturesEnabled =
    extractEntities ||
    extractTopics ||
    extractKeyphrases ||
    extractCitations ||
    extractSummaries;

  // Applies a stats request's outcome and settles isStatsLoading. The caller
  // sets the loading state first; this sets state only once the request
  // settles, so the mount effect can call it.
  const settleStats = (
    request: Promise<StatsResult>,
    showFeedback: boolean,
  ): Promise<void> =>
    request
      .then((result) => {
        setStats(result);

        if (showFeedback) {
          setProgress(100);
          setMessage('Tracking metrics refreshed.');
        }
      })
      .catch((error: any) => {
        console.error('Failed to fetch stats:', error);
        const errorMessage = getErrorMessage(error);
        setStatsError(errorMessage);

        if (showFeedback) {
          setProgress(0);
          setMessage(`ERROR: ${errorMessage}`);
        }
      })
      .finally(() => {
        setIsStatsLoading(false);
      });

  const fetchStats = async ({ showFeedback = false } = {}) => {
    setIsStatsLoading(true);
    setStatsError('');

    if (showFeedback) {
      setMessage('Refreshing tracking metrics…');
      setProgress(15);
    }

    await settleStats(
      api.get<StatsResult>('/arxiv/tracking/stats'),
      showFeedback,
    );
  };

  useEffect(() => {
    // isStatsLoading starts true, so the first load sets no state up front.
    void settleStats(api.get<StatsResult>('/arxiv/tracking/stats'), false);
  }, []);

  const toggleCategory = (category: string) => {
    setSelectedCategories((prev) =>
      prev.includes(category)
        ? prev.filter((item) => item !== category)
        : [...prev, category]
    );
  };

  const applyCategoryPreset = (preset: 'core' | 'all' | 'clear') => {
    if (preset === 'core') {
      setSelectedCategories(
        CORE_AI_CATEGORIES.filter((cat) => POPULAR_CATEGORIES.includes(cat))
      );
      return;
    }

    if (preset === 'all') {
      setSelectedCategories(POPULAR_CATEGORIES);
      return;
    }

    setSelectedCategories([]);
  };

  const handleTrackChanges = async () => {
    if (isAnyOperationRunning || selectedCategories.length === 0) {
      return;
    }

    setIsTracking(true);
    setTrackingResult(null);
    setMessage(`Tracking changes for ${selectedCategories.length} categories…`);
    setProgress(10);

    try {
      setProgress(30);
      const result = await api.postWithLongTimeout<TrackResult>(
        '/arxiv/tracking/track-categories',
        {
          categories: selectedCategories,
          days_back: daysBack,
          update_database: updateDatabase,
        },
      );

      setProgress(75);
      setTrackingResult(result);

      if (result.result.applied && updateDatabase) {
        setMessage(
          `Database updated with ${result.result.summary.new} new papers.`
        );
      } else {
        setMessage(
          `Found ${result.result.summary.new} new and ${result.result.summary.updated} updated papers.`
        );
      }

      setProgress(100);
      await fetchStats();
    } catch (error: any) {
      console.error('Tracking failed:', error);
      setProgress(0);
      setMessage(`ERROR: ${getArxivTrackingErrorMessage(error)}`);
    } finally {
      setIsTracking(false);
    }
  };

  const handleSearchPapers = async () => {
    if (isAnyOperationRunning || !searchQuery.trim()) {
      return;
    }

    setIsSearching(true);
    setIngestionResult(null);
    setMessage(`Searching arXiv for "${searchQuery}"…`);
    setProgress(10);
    setSearchResults(null);
    setSelectedPaperIds([]);

    try {
      setProgress(40);
      const results = await api.postWithLongTimeout<ArXivPaper[]>(
        '/arxiv/search',
        {
          query: searchQuery.trim(),
          max_results: maxResults,
          categories:
            useCategoryFilterForSearch && selectedCategories.length > 0
              ? selectedCategories
              : null,
        },
      );

      setProgress(100);
      setSearchResults(results);
      setMessage(`Found ${results.length} matching papers.`);
    } catch (error: any) {
      console.error('Search failed:', error);
      setProgress(0);
      setMessage(`ERROR: ${getErrorMessage(error)}`);
    } finally {
      setIsSearching(false);
    }
  };

  const togglePaperSelection = (paperId: string) => {
    setSelectedPaperIds((prev) =>
      prev.includes(paperId)
        ? prev.filter((id) => id !== paperId)
        : [...prev, paperId]
    );
  };

  const selectAllSearchResults = () => {
    if (!searchResults || searchResults.length === 0) {
      return;
    }

    setSelectedPaperIds(searchResults.map((paper) => paper.id));
  };

  const handleIngestSelected = async () => {
    if (isAnyOperationRunning || selectedPaperIds.length === 0) {
      return;
    }

    setIsIngesting(true);
    setIngestionResult(null);
    setMessage(
      `Queueing ingestion for ${selectedPaperIds.length} selected papers…`
    );
    setProgress(15);

    try {
      setProgress(45);
      const result = await api.postWithLongTimeout<IngestionResult>(
        '/arxiv/ingest',
        {
          paper_ids: selectedPaperIds,
          download_pdfs: downloadPdfs,
          extract_content: extractContentOnIngest,
          batch_size: Math.min(20, Math.max(1, selectedPaperIds.length)),
        },
      );

      setProgress(100);
      setIngestionResult(result);
      setMessage(
        `${result.paper_count} papers queued for background ingestion.`
      );
    } catch (error: any) {
      console.error('Ingestion failed:', error);
      setProgress(0);
      setMessage(`ERROR: ${getErrorMessage(error)}`);
    } finally {
      setIsIngesting(false);
    }
  };

  const handleExtractFeatures = async () => {
    if (isAnyOperationRunning) {
      return;
    }

    if (invalidExtractIds.length > 0) {
      const invalidPreview = invalidExtractIds.slice(0, 3).join(', ');
      const suffix = invalidExtractIds.length > 3 ? '…' : '';
      setMessage(
        `ERROR: Invalid arXiv IDs detected (${invalidExtractIds.length}): ${invalidPreview}${suffix}`
      );
      return;
    }

    if (parsedExtractIds.length === 0) {
      setMessage('ERROR: Add at least one paper ID before extraction.');
      return;
    }

    if (!hasExtractionFeaturesEnabled) {
      setMessage('ERROR: Enable at least one extraction option.');
      return;
    }

    setIsExtracting(true);
    setExtractionResult(null);
    setMessage(`Extracting features from ${parsedExtractIds.length} papers…`);
    setProgress(10);

    try {
      setProgress(35);
      const result = await api.postWithLongTimeout<ExtractionResult>(
        '/arxiv/extraction/extract-features',
        {
          paper_ids: parsedExtractIds,
          extract_entities: extractEntities,
          extract_topics: extractTopics,
          extract_citations: extractCitations,
          extract_keyphrases: extractKeyphrases,
          extract_summaries: extractSummaries,
          update_knowledge_graph: updateKG,
        },
      );

      setProgress(100);
      setExtractionResult(result);
      setMessage(`Features extracted for ${result.processed_count} papers.`);
    } catch (error: any) {
      console.error('Feature extraction failed:', error);
      setProgress(0);
      setMessage(`ERROR: ${getErrorMessage(error)}`);
    } finally {
      setIsExtracting(false);
    }
  };

  const displayMessage = hasMessageError
    ? message.replace(/^ERROR:\s*/, '')
    : message;

  const tabRefs = useRef<HTMLButtonElement[]>([]);

  const handleTabKeyDown = (
    e: React.KeyboardEvent<HTMLButtonElement>,
    index: number
  ) => {
    let nextIndex: number | null = null;
    if (e.key === 'ArrowRight') {
      nextIndex = (index + 1) % tabs.length;
    } else if (e.key === 'ArrowLeft') {
      nextIndex = (index - 1 + tabs.length) % tabs.length;
    } else if (e.key === 'Home') {
      nextIndex = 0;
    } else if (e.key === 'End') {
      nextIndex = tabs.length - 1;
    }
    if (nextIndex !== null) {
      e.preventDefault();
      setActiveTab(tabs[nextIndex].id);
      tabRefs.current[nextIndex]?.focus();
    }
  };

  return (
    <div className="mx-auto max-w-7xl space-y-6 p-4 sm:p-6">
      <div className="grid gap-4 xl:grid-cols-[minmax(0,1.4fr)_minmax(320px,0.9fr)]">
        <section className="overflow-hidden rounded-2xl border border-border bg-card p-5 sm:p-6">
          <div className="flex flex-col gap-5">
            <div className="flex items-start gap-3 sm:gap-4">
              <div className="shrink-0 rounded-xl border border-border bg-background p-3">
                <Search className="h-6 w-6 text-primary" aria-hidden="true" />
              </div>
              <div className="min-w-0 space-y-2">
                <h1 className="text-2xl font-semibold tracking-tight text-foreground sm:text-3xl">
                  Search arXiv
                </h1>
                <p className="max-w-2xl font-(family-name:--nous-font-body) text-sm leading-relaxed text-muted-foreground">
                  Search the public arXiv corpus and import papers directly into
                  your workspace for reading, extraction, and knowledge graph
                  enrichment.
                </p>
              </div>
            </div>

            <p className="font-(family-name:--nous-font-body) text-sm leading-relaxed text-muted-foreground">
              {isAuthLoading
                ? 'Checking your session…'
                : isGuest
                  ? 'Search and statistics stay open without signing in. Queueing ingestion, running extraction, and scanning categories need an authenticated workspace.'
                  : 'Tracking, ingestion, and extraction are all available in this workspace session.'}
            </p>
          </div>
        </section>

        <aside className="min-w-0 space-y-4">
          <div className="rounded-2xl border border-border bg-card p-5">
            <p className="text-sm font-medium text-foreground">
              {isAuthLoading
                ? 'Checking session…'
                : isGuest
                  ? 'Discovery mode'
                  : 'Workspace mode'}
            </p>
            <p className="mt-2 font-(family-name:--nous-font-body) text-sm leading-relaxed text-muted-foreground">
              {isAuthLoading
                ? 'Confirming your workspace access. Import, extraction, and new-paper checks unlock once your session is verified.'
                : isGuest
                  ? 'Public search and statistics are available now. Sign in to import papers, run extraction, and check for new papers.'
                  : 'Search, import, extraction, and new-paper checks are all available in this session.'}
            </p>

            <div className="mt-4 flex flex-wrap gap-2">
              {isAuthLoading ? (
                <span className="inline-flex items-center gap-2 rounded-lg border border-border px-4 py-2.5 text-sm font-medium text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  Verifying session…
                </span>
              ) : isGuest ? (
                <Link
                  href="/login"
                  className="inline-flex items-center gap-2 rounded-lg bg-primary px-4 py-2.5 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40 focus-visible:ring-offset-2 focus-visible:ring-offset-background"
                >
                  <LogIn className="h-4 w-4" aria-hidden="true" />
                  Sign in to unlock workspace
                </Link>
              ) : (
                <>
                  <button
                    type="button"
                    onClick={() => setActiveTab('tracking')}
                    className="inline-flex items-center gap-2 rounded-lg bg-primary px-4 py-2.5 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40 focus-visible:ring-offset-2 focus-visible:ring-offset-background"
                  >
                    Browse new papers
                    <ArrowRight className="h-4 w-4" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setActiveTab('stats')}
                    className="inline-flex items-center gap-2 rounded-lg border border-border px-4 py-2.5 text-sm font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40 focus-visible:ring-offset-2 focus-visible:ring-offset-background"
                  >
                    View statistics
                  </button>
                </>
              )}
            </div>
          </div>
        </aside>
      </div>

      <div className="rounded-lg border border-border bg-card">
        <div className="border-b border-border px-3 py-2 sm:px-4">
          <div className="overflow-x-auto">
            <div
              className="flex min-w-max items-center gap-1"
              role="tablist"
              aria-label="arXiv management sections"
            >
              {tabs.map((tab, i) => {
                const Icon = tab.icon;
                const isActive = activeTab === tab.id;

                return (
                  <button
                    key={tab.id}
                    id={`tab-${tab.id}`}
                    type="button"
                    role="tab"
                    aria-selected={isActive}
                    aria-controls={`panel-${tab.id}`}
                    ref={(el) => {
                      if (el) tabRefs.current[i] = el;
                    }}
                    tabIndex={isActive ? 0 : -1}
                    onClick={() => setActiveTab(tab.id)}
                    onKeyDown={(e) => handleTabKeyDown(e, i)}
                    className={cn(
                      'relative flex min-h-[44px] items-center gap-2 border-b-2 px-4 py-2 text-sm font-medium transition-colors touch-manipulation sm:min-h-0',
                      'focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-(--nous-sol)/40 focus-visible:ring-offset-2 focus-visible:ring-offset-background',
                      isActive
                        ? 'border-primary text-foreground'
                        : 'border-transparent text-muted-foreground hover:text-foreground'
                    )}
                  >
                    <Icon className="h-4 w-4" aria-hidden="true" />
                    {tab.label}
                  </button>
                );
              })}
            </div>
          </div>

          {(isTracking ||
            isSearching ||
            isIngesting ||
            isExtracting ||
            message) && (
            <div className="mt-3 space-y-2 rounded-lg border border-border bg-background p-3">
              {(isTracking || isSearching || isIngesting || isExtracting) && (
                <ProgressBar
                  value={progress}
                  label={
                    isTracking
                      ? 'Tracking progress'
                      : isSearching
                        ? 'Search progress'
                        : isIngesting
                          ? 'Ingestion progress'
                          : 'Extraction progress'
                  }
                />
              )}
              {message && (
                <div
                  role={hasMessageError ? 'alert' : 'status'}
                  className={cn(
                    'flex items-start gap-2 rounded-md border px-3 py-2 text-sm leading-relaxed',
                    hasMessageError
                      ? 'border-(--nous-mars)/30 bg-(--nous-mars)/10 text-(--nous-mars)'
                      : 'border-border bg-card text-muted-foreground'
                  )}
                >
                  {hasMessageError && (
                    <AlertCircle
                      className="mt-0.5 h-4 w-4 shrink-0"
                      aria-hidden="true"
                    />
                  )}
                  <span>{displayMessage}</span>
                </div>
              )}
            </div>
          )}
        </div>

        <div className="p-4 sm:p-6 lg:p-7">
          <AnimatePresence>
            <m.section
              key={activeTab}
              id={`panel-${activeTab}`}
              role="tabpanel"
              aria-labelledby={`tab-${activeTab}`}
              initial={reduce ? false : { opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.15 }}
              className="min-h-[420px]"
            >
              {activeTab === 'tracking' && (
                <TrackingTab
                  isAuthenticated={isAuthenticated}
                  selectedCategories={selectedCategories}
                  daysBack={daysBack}
                  updateDatabase={updateDatabase}
                  popularCategories={POPULAR_CATEGORIES}
                  isAnyOperationRunning={isAnyOperationRunning}
                  isTracking={isTracking}
                  isStatsLoading={isStatsLoading}
                  trackingResult={trackingResult}
                  onApplyCategoryPreset={applyCategoryPreset}
                  onToggleCategory={toggleCategory}
                  onDaysBackChange={setDaysBack}
                  onUpdateDatabaseChange={setUpdateDatabase}
                  onTrackChanges={handleTrackChanges}
                  onRefreshMetrics={() => fetchStats({ showFeedback: true })}
                />
              )}

              {activeTab === 'ingest' && (
                <IngestTab
                  isAuthenticated={isAuthenticated}
                  searchQuery={searchQuery}
                  maxResults={maxResults}
                  useCategoryFilterForSearch={useCategoryFilterForSearch}
                  selectedCategoriesCount={selectedCategories.length}
                  selectedCategories={selectedCategories}
                  extractContentOnIngest={extractContentOnIngest}
                  downloadPdfs={downloadPdfs}
                  isAnyOperationRunning={isAnyOperationRunning}
                  isSearching={isSearching}
                  selectedPaperIds={selectedPaperIds}
                  isIngesting={isIngesting}
                  searchResults={searchResults}
                  canSelectAllResults={canSelectAllResults}
                  ingestionResult={ingestionResult}
                  onSearchQueryChange={setSearchQuery}
                  onMaxResultsChange={setMaxResults}
                  onUseCategoryFilterChange={setUseCategoryFilterForSearch}
                  onExtractContentChange={setExtractContentOnIngest}
                  onDownloadPdfsChange={setDownloadPdfs}
                  onSearchPapers={handleSearchPapers}
                  onClearSearch={() => {
                    setSearchResults(null);
                    setSelectedPaperIds([]);
                    setSearchQuery('');
                  }}
                  onIngestSelected={handleIngestSelected}
                  onSendIdsToExtract={() => {
                    if (selectedPaperIds.length > 0) {
                      setExtractPaperIds(selectedPaperIds.join('\n'));
                      setActiveTab('extract');
                    }
                  }}
                  onSelectAllSearchResults={selectAllSearchResults}
                  onClearSelectedPaperIds={() => setSelectedPaperIds([])}
                  onTogglePaperSelection={togglePaperSelection}
                />
              )}

              {activeTab === 'extract' && (
                <ExtractTab
                  isAuthenticated={isAuthenticated}
                  extractPaperIds={extractPaperIds}
                  parsedExtractIds={parsedExtractIds}
                  invalidExtractIds={invalidExtractIds}
                  isAnyOperationRunning={isAnyOperationRunning}
                  isExtracting={isExtracting}
                  extractionResult={extractionResult}
                  extractEntities={extractEntities}
                  extractTopics={extractTopics}
                  extractKeyphrases={extractKeyphrases}
                  extractCitations={extractCitations}
                  extractSummaries={extractSummaries}
                  updateKG={updateKG}
                  onExtractPaperIdsChange={setExtractPaperIds}
                  onExtractEntitiesChange={setExtractEntities}
                  onExtractTopicsChange={setExtractTopics}
                  onExtractKeyphrasesChange={setExtractKeyphrases}
                  onExtractCitationsChange={setExtractCitations}
                  onExtractSummariesChange={setExtractSummaries}
                  onUpdateKGChange={setUpdateKG}
                  onExtractFeatures={handleExtractFeatures}
                  onClearExtract={() => {
                    setExtractPaperIds('');
                    setExtractionResult(null);
                  }}
                />
              )}

              {activeTab === 'stats' && (
                <StatsTab
                  stats={stats}
                  statsError={statsError}
                  isAnyOperationRunning={isAnyOperationRunning}
                  isStatsLoading={isStatsLoading}
                  onRefresh={() => fetchStats({ showFeedback: true })}
                />
              )}
            </m.section>
          </AnimatePresence>
        </div>
      </div>
    </div>
  );
}
