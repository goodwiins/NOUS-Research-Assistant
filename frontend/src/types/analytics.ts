// Analytics Types for RAG System
import type { ReactNode } from 'react';

// Analytics tracking types
export type AnalyticsProvider = 'google-analytics' | 'plausible' | 'custom' | 'none';

export interface AnalyticsConfig {
  enabled?: boolean;
  trackingId?: string;
  debug?: boolean;
  anonymizeIp?: boolean;
  sampleRate?: number;
  // Extended properties for lib/analytics.ts
  provider?: AnalyticsProvider;
  measurementId?: string;
  customEndpoint?: string;
  trackPageViews?: boolean;
  trackEvents?: boolean;
  enableDebug?: boolean;
}

export interface AnalyticsEvent {
  name?: string;
  event?: string; // Alternative to name for AnalyticsService
  category?: string;
  action?: string;
  label?: string;
  value?: number;
  properties?: Record<string, unknown>;
  timestamp?: string;
  // Extended properties used by AnalyticsService
  userId?: string;
  sessionId?: string;
  page?: string;
  userAgent?: string;
  referrer?: string;
}

export interface PageView {
  path: string;
  title?: string;
  referrer?: string;
  properties?: Record<string, unknown>;
  timestamp?: string;
  // Extended properties used by AnalyticsService
  userId?: string;
  sessionId?: string;
  userAgent?: string;
}

export interface UserSession {
  id: string;
  userId?: string;
  startTime: string;
  endTime?: string;
  pageViews: PageView[];
  events: AnalyticsEvent[];
}

export interface RAGTriadMetrics {
  context_relevance: MetricScore;
  answer_relevance: MetricScore;
  groundedness: MetricScore;
  overall_score: number;
  timestamp: string;
  metadata?: Record<string, any>;
}

export interface MetricScore {
  score: number;
  confidence: number;
  samples: number;
  trend?: TrendData;
}

export interface TrendData {
  direction: 'up' | 'down' | 'stable';
  percentage: number;
  comparison_period?: string;
}

export interface SystemPerformanceMetrics {
  latency: LatencyMetrics;
  throughput: ThroughputMetrics;
  error_rate: ErrorRateMetrics;
  resource_utilization: ResourceMetrics;
  timestamp: string;
}

export interface LatencyMetrics {
  average: number;
  p50: number;
  p95: number;
  p99: number;
  unit: 'ms' | 's';
}

export interface ThroughputMetrics {
  requests_per_second: number;
  queries_per_minute: number;
  peak_throughput: number;
}

export interface ErrorRateMetrics {
  total_errors: number;
  error_rate: number;
  error_types: Record<string, number>;
}

export interface ResourceMetrics {
  cpu_usage: number;
  memory_usage: number;
  disk_usage: number;
  network_usage: number;
}

export interface SystemUsageMetrics {
  total_queries: number;
  unique_users: number;
  active_sessions: number;
  popular_queries: QueryFrequency[];
  user_behavior: UserBehaviorMetrics;
  timestamp: string;
}

export interface QueryFrequency {
  query: string;
  frequency: number;
  avg_response_time: number;
  success_rate: number;
}

export interface UserBehaviorMetrics {
  avg_session_duration: number;
  avg_queries_per_session: number;
  bounce_rate: number;
  return_rate: number;
}

export type TimeRangePreset =
  | '1h'
  | '24h'
  | '7d'
  | '30d'
  | '90d'
  | 'custom';

export interface CustomTimeRange {
  start: string;
  end: string;
}

export type TimeRange = TimeRangePreset | CustomTimeRange;

export interface AnalyticsFilters {
  timeRange?: TimeRange;
  startDate?: string;
  endDate?: string;
  metricType?: string;
  groupBy?: 'hour' | 'day' | 'week' | 'month';
  tags?: string[];
  documentIds?: string[];
  modalities?: string[];
  queryTypes?: string[];
  userSegments?: string[];
  performanceThresholds?: {
    answer_relevancy: number;
    faithfulness: number;
    contextual_relevancy: number;
  };
}

export interface MetricCardProps {
  title: string;
  value: number | string;
  unit?: string;
  trend?: TrendData;
  status?: 'success' | 'warning' | 'error' | 'info';
  description?: string;
  icon?: ReactNode;
  loading?: boolean;
  threshold?: number;
  error?: string | null;
  onClick?: () => void;
}

export interface ChartData {
  timestamp: string;
  value: number;
  label?: string;
  metadata?: Record<string, any>;
}

export interface AnalyticsDashboardData {
  ragTriadMetrics: RAGTriadMetrics;
  performanceAnalytics: SystemPerformanceMetrics;
  usageAnalytics: SystemUsageMetrics;
  recentActivity: ActivityItem[];
}

export interface ActivityItem {
  id: string;
  type: 'query' | 'evaluation' | 'error' | 'alert';
  description: string;
  timestamp: string;
  severity?: 'low' | 'medium' | 'high' | 'critical';
  metadata?: Record<string, any>;
}

// Search Analytics
export interface SearchAnalyticsData {
  top_queries: QueryFrequency[];
  query_categories: QueryCategory[];
  search_trends: SearchTrend[];
  failed_queries: FailedQuery[];
}

export interface QueryCategory {
  category: string;
  count: number;
  avg_score: number;
  queries: Array<{ query: string; frequency: number }>;
}

export interface SearchTrend {
  date: string;
  total_searches: number;
  unique_queries: number;
  avg_results: number;
}

export interface FailedQuery {
  query: string;
  count: number;
  last_attempt: string;
  reason?: string;
}

// Quality Metrics
export interface QualityMetrics {
  accuracy: number;
  precision: number;
  recall: number;
  f1_score: number;
  user_satisfaction: number;
}

// Recommendation types
export interface RecommendationData {
  recommendations: Recommendation[];
  priority: 'low' | 'medium' | 'high';
}

export interface Recommendation {
  id: string;
  type: 'performance' | 'quality' | 'usage' | 'cost';
  title: string;
  description: string;
  impact: 'low' | 'medium' | 'high';
  effort: 'low' | 'medium' | 'high';
  action_items: string[];
}

// Local models for the legacy services/analytics/analyticsApi.ts client.
// Its /analytics/{metrics,graph,dashboards,widgets,reports,alerts} routes have
// no operation in backend/openapi.json. Keep these separate from generated
// contracts for the supported behavior, performance and quality endpoints.
export interface AnalyticsMetric {
  id: string;
  name: string;
  value: number | string;
  unit?: string;
  trend?: {
    direction: 'up' | 'down' | 'stable';
    percentage: number;
    period: string;
  };
  metadata?: Record<string, unknown>;
}

export interface TimeSeriesData {
  timestamp: string;
  value: number;
  metadata?: Record<string, unknown>;
}

export interface AnalyticsGraphNode {
  id: string;
  label: string;
  type: string;
  properties: Record<string, unknown>;
  position?: { x: number; y: number };
  color?: string;
  size?: number;
}

export interface AnalyticsGraphEdge {
  id: string;
  source: string;
  target: string;
  type: string;
  properties: Record<string, unknown>;
  weight?: number;
  color?: string;
}

export interface AnalyticsGraphData {
  nodes: AnalyticsGraphNode[];
  edges: AnalyticsGraphEdge[];
  metadata: {
    totalNodes: number;
    totalEdges: number;
    lastUpdated: string;
  };
}

export interface Widget {
  id: string;
  type: 'metric' | 'chart' | 'graph' | 'table' | 'text';
  title: string;
  position: { x: number; y: number; width: number; height: number };
  config: Record<string, unknown>;
  data: unknown;
  lastUpdated: string;
  isRefreshing: boolean;
}

export interface Dashboard {
  id: string;
  name: string;
  description?: string;
  widgets: Widget[];
  layout: 'grid' | 'free';
  createdAt: string;
  updatedAt: string;
  isPublic: boolean;
  tags: string[];
}

export interface Report {
  id: string;
  name: string;
  type: 'summary' | 'detailed' | 'custom';
  schedule?: {
    frequency: 'daily' | 'weekly' | 'monthly';
    time: string;
    enabled: boolean;
  };
  format: 'pdf' | 'csv' | 'json';
  recipients: string[];
  lastGenerated?: string;
  nextRun?: string;
  template: string;
  config: Record<string, unknown>;
}

export interface AlertRule {
  id: string;
  name: string;
  metric: string;
  condition: 'greater_than' | 'less_than' | 'equals' | 'not_equals';
  threshold: number;
  enabled: boolean;
  channels: ('email' | 'webhook' | 'slack')[];
  lastTriggered?: string;
}

// Backward compatibility exports
export type { SystemPerformanceMetrics as PerformanceMetrics };
export type { SystemUsageMetrics as UsageMetrics };
export type { SystemPerformanceMetrics as PerformanceAnalytics };
export type { SystemUsageMetrics as UsageAnalytics };
