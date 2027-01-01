/**
 * 2027-01-01: plain words for the raw codes the payments and booking services return (the e2e test found
 * `pending_approval`, `tenant:<slug>:revenue`, payout UUIDs and "legacy rail" on the owner's Billing page).
 */

const PAYOUT_STATES: Record<string, string> = {
  pending_approval: "Waiting for your approval",
  reserved: "In progress",
  in_flight: "In progress",
  prepared: "In progress",
  committed: "Paid",
  completed: "Paid",
  failed: "Failed",
  resolved_failed: "Failed — money returned",
  aborted: "Cancelled — money returned",
};

/** "pending_approval" -> "Waiting for your approval"; unknown codes lose their underscores. */
export function payoutStateLabel(state: string | null | undefined): string {
  const key = String(state ?? "").toLowerCase();
  return PAYOUT_STATES[key] ?? humanize(key);
}

/** "tenant:leadway-pensure:revenue" -> "Revenue"; "tenant:x:deposits" -> "Deposits held". */
export function ledgerAccountLabel(account: string): string {
  const last = account.split(":").pop() ?? account;
  if (last === "deposits") return "Deposits held";
  if (last === "revenue") return "Revenue";
  return humanize(last);
}

/** A short reference people can read out ("29C4-4543") instead of a full UUID. */
export function shortRef(id: string | null | undefined): string {
  const hex = String(id ?? "").replace(/[^0-9a-f]/gi, "").toUpperCase();
  return hex.length >= 8 ? `${hex.slice(0, 4)}-${hex.slice(4, 8)}` : String(id ?? "");
}

/** "resolved_failed" -> "Resolved failed"; "" -> "". */
export function humanize(code: string): string {
  const words = String(code ?? "").replace(/[_-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "";
}
