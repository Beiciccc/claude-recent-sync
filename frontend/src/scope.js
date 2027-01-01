import { sessionTitle } from "./comparisonData.js";

const fold = (text) => text.normalize("NFKC").toLocaleLowerCase("zh-CN");

export function scopeRows(sessions) {
  return sessions.map((session) => ({
    ...session, label: sessionTitle({ title: session.title, invalid: session.issue === "invalid_index" }),
    text: fold([session.title, session.cwd, session.indexName].filter(Boolean).join(" ")),
  }));
}

export function scopeMatches(rows, { query, project, onlySelected, sort }, selected) {
  const terms = fold(query.trim()).split(/\s+/).filter(Boolean);
  const matches = rows.filter((row) => (!project || row.cwd === project) &&
    (!onlySelected || selected.has(row.indexName)) && terms.every((term) => row.text.includes(term)));
  if (sort === "size") matches.sort((a, b) => (b.transcriptBytes || 0) - (a.transcriptBytes || 0));
  return matches;
}

export function toggleScope(selection, rows, checked) {
  const next = new Set(selection);
  for (const row of rows) {
    if (row.invalid) continue;
    if (checked) next.add(row.indexName);
    else next.delete(row.indexName);
  }
  return next;
}

export function toScope(selected, sessions) {
  if (selected.size === 0) throw new Error("至少选择一个来源会话。");
  return sessions.every((session) => selected.has(session.indexName)) ? null : [...selected].sort();
}

export function scopeSummary(rows, selected) {
  const projects = new Set();
  let bytes = 0;
  for (const row of rows) {
    if (!selected.has(row.indexName)) continue;
    if (row.cwd) projects.add(row.cwd);
    bytes += row.transcriptBytes || 0;
  }
  return { projects: projects.size, bytes };
}

// A shortcut must select exactly the profile whose count and date it showed.
// Local Agent can create empty workspaces; those are destinations only.
export function workspaceOptions(accounts, selection, receiving) {
  const other = receiving ? "source" : "target";
  return accounts.flatMap((account) => {
    if (receiving && account.isPackage) return [];
    return account.profiles.filter((profile) =>
      (receiving || profile.sessionCount > 0) &&
      !(account.key === selection[other] && profile.profileId === selection[other + "Profile"]))
      .sort((a, b) => Number(b.profileId === account.defaultProfileId) - Number(a.profileId === account.defaultProfileId)
        || (b.newestSessionMtime || 0) - (a.newestSessionMtime || 0))
      .map((profile) => ({ account, profile }));
  });
}
