import { Badge } from './ui/badge';
import { RISK_BADGE_CLASSES, RISK_LABELS, toRiskLevel } from '../lib/riskLevels';

/** Colour-coded risk pill. Unknown values show as "Not assessed", never as low. */
export function RiskBadge({ level: rawLevel, size = 'default', suffix = '' }) {
  const level = toRiskLevel(rawLevel);
  return (
    <Badge
      variant="outline"
      data-risk={level || 'none'}
      className={`whitespace-nowrap ${level ? RISK_BADGE_CLASSES[level] : 'bg-gray-500/10 text-gray-500'} ${size === 'lg' ? 'text-sm px-3 py-1' : ''}`}
    >
      {level ? `${RISK_LABELS[level]}${suffix}` : 'Not assessed'}
    </Badge>
  );
}
