import { createContext, useCallback, useContext, useEffect, useId, useState } from "react";

/**
 * Problems in editor state that never reaches the draft, such as a repeated alias row that
 * the saved map cannot hold. The page counts them as unsaved and blocks saving.
 */
type Report = (key: string, issue: string | null) => void;

const DraftIssuesContext = createContext<Report | null>(null);
export const DraftIssuesProvider = DraftIssuesContext.Provider;

export function useDraftIssues(): [issues: string[], report: Report] {
  const [byKey, setByKey] = useState<Record<string, string>>({});
  const report = useCallback<Report>((key, issue) => {
    setByKey((current) => {
      if ((current[key] ?? null) === issue) return current;
      const next = { ...current };
      if (issue === null) delete next[key];
      else next[key] = issue;
      return next;
    });
  }, []);
  return [Object.values(byKey), report];
}

/** Reports `issue` (null: none) to the enclosing page while the component is mounted. */
export function useDraftIssue(issue: string | null) {
  const report = useContext(DraftIssuesContext);
  const key = useId();
  useEffect(() => {
    report?.(key, issue);
  }, [report, key, issue]);
  useEffect(() => () => report?.(key, null), [report, key]);
}
