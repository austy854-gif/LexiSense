import { AlertTriangle, ShieldAlert, ShieldCheck } from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from './ui/card';
import { RiskBadge } from './RiskBadge';
import { RISK_BORDER_CLASSES, RISK_TEXT_CLASSES, clauseFlags } from '../lib/riskLevels';

/** High-liability clauses found in the contract, worst first, with the wording that triggered each. */
export function ClauseFlags({ contract }) {
  // Contracts with no stored text have never been scanned: say nothing rather than "all clear".
  if (!contract?.riskAssessment) return null;
  const flags = clauseFlags(contract);

  if (flags.length === 0) {
    return (
      <Card data-testid="clause-flags-empty">
        <CardContent className="flex items-start gap-3 p-4">
          <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <p className="text-sm text-muted-foreground">
            We didn&apos;t spot uncapped liability, unusual indemnities or one-sided termination terms.
            This is an automated check, so still read the contract before you sign.
          </p>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card data-testid="clause-flags">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-lg">
          <ShieldAlert className={`h-5 w-5 ${RISK_TEXT_CLASSES[flags[0].severity]}`} aria-hidden="true" />
          {flags.length === 1 ? '1 clause to review' : `${flags.length} clauses to review`}
        </CardTitle>
        <p className="text-sm text-muted-foreground">
          Automated flags to help your review. They are not legal advice.
        </p>
      </CardHeader>
      <CardContent>
        <ul className="space-y-3">
          {flags.map((flag, i) => (
            <li
              key={i}
              data-testid="clause-flag"
              className={`rounded-lg border border-l-4 border-border bg-card p-4 ${RISK_BORDER_CLASSES[flag.severity]}`}
            >
              <div className="flex flex-wrap items-center gap-2">
                <AlertTriangle className={`h-4 w-4 shrink-0 ${RISK_TEXT_CLASSES[flag.severity]}`} aria-hidden="true" />
                <p className="font-medium">{flag.title}</p>
                <RiskBadge level={flag.severity} />
                <span className="text-xs text-muted-foreground">
                  {flag.category}{flag.fromAi ? ' · Found by AI' : ''}
                </span>
              </div>
              {flag.explanation && <p className="mt-2 text-sm">{flag.explanation}</p>}
              {flag.excerpt && (
                <blockquote className="mt-2 break-words border-l-2 border-border pl-3 text-sm italic text-muted-foreground">
                  {flag.excerpt}
                </blockquote>
              )}
              {flag.recommendation && (
                <p className="mt-2 text-sm text-muted-foreground">
                  <span className="font-medium">Recommendation:</span> {flag.recommendation}
                </p>
              )}
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}
