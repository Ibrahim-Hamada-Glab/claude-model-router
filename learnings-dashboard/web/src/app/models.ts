export type Outcome = 'success' | 'partial' | 'failure';

export interface LearningRecord {
  id: string;
  ts: string;
  taskType: string;
  summary: string;
  approach: string;
  outcome: Outcome;
  whatWorked: string;
  whatFailed: string;
  confidence: number;
  tags: string[];
  supersedesId: string | null;
  humanConfirmed: boolean;
}

export interface RepoLearning {
  repo: string;
  record: LearningRecord;
}

export interface TypeStat {
  repo: string;
  taskType: string;
  total: number;
  recent: number;
  recentFailureRate: number;
  tooFew: boolean;
  flagged: boolean;
}

export interface RecordUsage {
  repo: string;
  id: string;
  recalled: number;
  used: number;
  lastNote: string | null;
  pruneCandidate: boolean;
}

export interface RepoUsage {
  repo: string;
  recalls: number;
  hits: number;
}

export interface Dashboard {
  generatedAt: string;
  records: RepoLearning[];
  stats: TypeStat[];
  usage: RecordUsage[];
  repoUsage: RepoUsage[];
  badLines: string[];
}
