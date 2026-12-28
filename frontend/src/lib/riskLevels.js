/**
 * Contract risk levels, mildest first. The backend (services/clause_risk.py)
 * decides the level; this file only says how each one looks.
 */
export const RISK_LEVELS = ['low', 'medium', 'high', 'critical'];

export const RISK_LABELS = { low: 'Low', medium: 'Medium', high: 'High', critical: 'Critical' };

/** Badge colours. Critical is a solid fill so it can't be mistaken for high. */
export const RISK_BADGE_CLASSES = {
  low: 'bg-[hsl(var(--risk-low)/0.12)] text-[hsl(var(--risk-low))] border-[hsl(var(--risk-low)/0.2)]',
  medium: 'bg-[hsl(var(--risk-medium)/0.12)] text-[hsl(var(--risk-medium))] border-[hsl(var(--risk-medium)/0.2)]',
  high: 'bg-red-500/10 text-red-500 border-red-500/20', // App.css remaps to the AA-safe orange tone
  critical: 'bg-[hsl(var(--risk-critical))] text-[hsl(var(--risk-critical-foreground))] border-transparent',
};

export const RISK_TEXT_CLASSES = {
  low: 'text-[hsl(var(--risk-low))]',
  medium: 'text-[hsl(var(--risk-medium))]',
  high: 'text-[hsl(var(--risk-high))]',
  critical: 'text-[hsl(var(--risk-critical))]',
};

export const RISK_BORDER_CLASSES = {
  low: 'border-l-[hsl(var(--risk-low))]',
  medium: 'border-l-[hsl(var(--risk-medium))]',
  high: 'border-l-[hsl(var(--risk-high))]',
  critical: 'border-l-[hsl(var(--risk-critical))]',
};

const CATEGORY_LABELS = {
  uncapped_liability: 'Liability',
  non_standard_indemnification: 'Indemnification',
  rogue_termination: 'Termination',
};

/** Any value → a known level, or null (never assessed / unexpected value). */
export function toRiskLevel(value) {
  const level = typeof value === 'string' ? value.trim().toLowerCase() : '';
  return RISK_LEVELS.includes(level) ? level : null;
}

const text = (value) => (typeof value === 'string' ? value.trim() : '');

/** Clause flags from a contract, safe to render. Malformed entries are dropped. */
export function clauseFlags(contract) {
  const flags = contract?.riskAssessment?.flags;
  if (!Array.isArray(flags)) return [];
  return flags
    .filter((f) => f && typeof f === 'object' && text(f.title) && toRiskLevel(f.severity))
    .map((f) => ({
      title: text(f.title),
      severity: toRiskLevel(f.severity),
      category: CATEGORY_LABELS[f.category] || 'Clause',
      excerpt: text(f.excerpt),
      explanation: text(f.explanation),
      recommendation: text(f.recommendation),
      fromAi: f.source === 'ai',
    }));
}

/** 0–100, or null when the contract has no score. */
export function riskScore(contract) {
  const score = contract?.riskAssessment?.score;
  return Number.isFinite(score) ? score : null;
}
