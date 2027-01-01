export function shortId(value) {
  if (typeof value !== "string" || !value) return "未识别";
  if (value.length <= 12) return value;
  return `${value.slice(0, 8)}…`;
}

export function accountName(data, accounts = []) {
  if (!data) return "未选择";
  const key = data.accountKey || data.key;
  const id = data.accountId || data.account_id;
  const deployment = data.deployment || (data.session_dir?.includes("/Claude-3p/") ? "Claude-3p"
    : data.session_dir?.includes("/Claude/") ? "Claude" : null);
  const matches = key ? accounts.filter((row) => row.key === key)
    : accounts.filter((row) => !row.isPackage && row.accountId === id && (!deployment || row.deployment === deployment));
  const row = matches.length === 1 ? matches[0] : null;
  return row?.email || data.email || row?.displayName || data.displayName || "未绑定邮箱";
}

export function formatDate(value, includeTime = true) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    ...(includeTime ? { hour: "2-digit", minute: "2-digit", hour12: false } : {}),
  }).format(date);
}

export function formatRelative(value) {
  if (!value) return "暂无记录";
  const delta = Date.now() - new Date(value).getTime();
  if (Number.isNaN(delta)) return "—";
  if (delta < 60_000) return "刚刚";
  if (delta < 3_600_000) return `${Math.max(1, Math.floor(delta / 60_000))} 分钟前`;
  if (delta < 86_400_000) return `${Math.floor(delta / 3_600_000)} 小时前`;
  return formatDate(value);
}
