export interface FiltersDto {
  repos: string[];
  models: string[];
  from: string;
  to: string;
}

export interface CountDto { label: string; count: number; }

export interface OverviewDto {
  tasks: number;
  passRate: number | null;
  firstPassRate: number | null;
  weightedScore: number | null;
  totalTokens: number;
  totalMinutes: number;
  claudeTokensSavedEstimate: number;
  offloadedTasks: number;
  fallbackRate: number | null;
  escalationRate: number | null;
  explorationTasks: number;
  tasksByModel: CountDto[];
}

export interface ModelRowDto {
  size: string;
  model: string;
  tasks: number;
  weightedScore: number | null;
  firstPassRate: number | null;
  bugsPer100Lines: number | null;
  scopeDriftRate: number | null;
  avgMinutes: number | null;
  avgTokens: number | null;
  avgLeadMinutes: number | null;
}

export interface HeatCellDto { model: string; key: string; tasks: number; weightedScore: number | null; }

export interface ReviewerDto {
  reviewer: string;
  reviews: number;
  firstPassFindings: number;
  confirmed: number;
  rejected: number;
  precision: number | null;
  avgChecklistNotMet: number | null;
}

export interface CalibrationDto {
  plannedSize: string;
  tasks: number;
  avgFiles: number | null;
  avgLines: number | null;
  avgRounds: number | null;
  fileLimit: number | null;
  underestimated: boolean;
}

export interface MatrixCellDto { plannedSize: string; actualSize: string; tasks: number; }
export interface TrendDto { week: string; model: string; tasks: number; avgScore: number | null; }
export interface RepoDto { repo: string; tasks: number; passRate: number | null; avgScore: number | null; }
export interface ExplorationDto { size: string; model: string; tasks: number; avgScore: number | null; }

export interface InsightsDto {
  overview: OverviewDto;
  models: ModelRowDto[];
  byWork: HeatCellDto[];
  byTag: HeatCellDto[];
  reviewers: ReviewerDto[];
  calibration: CalibrationDto[];
  sizeMatrix: MatrixCellDto[];
  trends: TrendDto[];
  repos: RepoDto[];
  exploration: ExplorationDto[];
}

export interface BarItem { label: string; value: number; }

export const SIZES = ['S', 'M', 'L', 'XL'];
