"use client";

/**
 * SPEC-W99 (innovation #11 MVP): DFSP quote marketplace + payout
 * reconciliation panels for the Billing page.
 *
 * Quote comparison fans a real FSPIOP POST /quotes out to every DFSP the
 * payments-service has configured (PAYOUT_DFSPS) and ranks the verified
 * quotes by receive amount. SPEC-W100 (phase 2): for NGN comparisons each
 * ranked row offers a "Pay out via {fsp}" action that binds the real payout
 * to that DFSP (dfsp_fsp_id) — one idempotency key per comparison result,
 * behind a confirm() — while non-NGN comparisons stay read-only.
 */
import * as React from "react";
import { GitCompareArrows, ShieldCheck } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input, Label, Select } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableEmpty,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatMoney } from "@/lib/utils";
import { ledgerAccountLabel, payoutStateLabel, shortRef } from "@/lib/plain-words";
import type { ReconCheck } from "@/lib/types";
import type {
  Beneficiary,
  Payout,
  PayoutQuoteComparison,
  ReconciliationReport,
} from "@/lib/types";

function moneyStr(cents: number | null | undefined, currency: string): string {
  if (cents === null || cents === undefined) return "—";
  return formatMoney(cents, currency);
}

/** Parse a decimal major-unit input into minor units; null when invalid. */
function toCents(raw: string): number | null {
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return null;
  return Math.round(n * 100);
}

export function QuoteComparisonCard({
  orgSlug,
  beneficiaries,
}: {
  orgSlug: string;
  beneficiaries: Beneficiary[] | null;
}) {
  const [beneficiaryId, setBeneficiaryId] = React.useState<string>("");
  const [amount, setAmount] = React.useState<string>("");
  const [currency, setCurrency] = React.useState<string>("NGN");
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [result, setResult] = React.useState<PayoutQuoteComparison | null>(
    null,
  );
  // W100: ONE idempotency key per comparison result — re-clicking "Pay out"
  // after a retry/refresh replays the same payout instead of duplicating it.
  const [payoutKey, setPayoutKey] = React.useState<string>("");
  const [payingFsp, setPayingFsp] = React.useState<string | null>(null);
  const [payOutcome, setPayOutcome] = React.useState<{
    fsp: string;
    ok: boolean;
    message: string;
  } | null>(null);

  React.useEffect(() => {
    if (!beneficiaryId && beneficiaries && beneficiaries.length > 0) {
      setBeneficiaryId(beneficiaries[0].id);
    }
  }, [beneficiaries, beneficiaryId]);

  const compare = async (e: React.FormEvent) => {
    e.preventDefault();
    const cents = toCents(amount);
    if (cents === null) {
      setError("Enter an amount greater than zero.");
      return;
    }
    if (!beneficiaryId) {
      setError("Register and select a payout beneficiary first.");
      return;
    }
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const data = await api.post<PayoutQuoteComparison>(
        "/api/payments/v1/payouts/quotes",
        {
          tenant_id: orgSlug,
          amount_cents: cents,
          currency,
          beneficiary_id: beneficiaryId,
        },
      );
      setResult(data);
      setPayoutKey(crypto.randomUUID());
      setPayOutcome(null);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Quote comparison failed unexpectedly.",
      );
    } finally {
      setBusy(false);
    }
  };

  const quoteByFsp = new Map(
    (result?.quotes ?? []).map((q) => [q.fsp_id, q] as const),
  );

  // W100 C3: bind the real payout to the chosen DFSP. NGN-only (P-13
  // execution is unchanged); the service validates the binding BEFORE any
  // ledger hold and re-quotes the DFSP atomically at execution time.
  const payVia = async (fsp: string) => {
    if (!result || result.currency !== "NGN" || !payoutKey) return;
    const ok = window.confirm(
      `Pay out ${formatMoney(result.amount_cents, "NGN")} to the selected beneficiary via ${fsp}? ` +
        `This moves real money on the ${fsp} rail.`,
    );
    if (!ok) return;
    setPayingFsp(fsp);
    setPayOutcome(null);
    try {
      const payout = await api.post<Payout>("/api/payments/v1/payouts", {
        tenant_id: orgSlug,
        beneficiary_id: result.beneficiary_id,
        amount: result.amount_cents,
        amount_cents: result.amount_cents,
        currency: "NGN",
        idempotency_key: payoutKey,
        dfsp_fsp_id: fsp,
      });
      setPayOutcome({
        fsp,
        ok: true,
        message:
          payout.status === "pending_approval"
            ? `Payout ${payout.payout_id ?? payout.id} is parked for owner approval (funds reserved, ${fsp} not called yet).`
            : `Payout ${payout.payout_id ?? payout.id} committed on ${fsp}.`,
      });
    } catch (err) {
      setPayOutcome({
        fsp,
        ok: false,
        message:
          err instanceof ApiError
            ? err.message
            : "Payout failed unexpectedly.",
      });
    } finally {
      setPayingFsp(null);
    }
  };

  return (
    <Card className="mt-6">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <GitCompareArrows className="h-4 w-4" /> Compare payout providers
        </CardTitle>
        <CardDescription>
          See what each payment provider would charge before you pay out.{" "}
          <span className="font-medium">
            Prices change quickly, so a fresh price is asked for when you pay
            out. Only naira payouts can be sent from here; other currencies
            are for comparison.
          </span>
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={compare} className="flex flex-wrap items-end gap-3">
          <div className="grid min-w-48 flex-1 gap-1.5">
            <Label htmlFor="quote-beneficiary">Beneficiary</Label>
            <Select
              id="quote-beneficiary"
              value={beneficiaryId}
              onChange={(e) => setBeneficiaryId(e.target.value)}
            >
              {(beneficiaries ?? []).map((b) => (
                <option key={b.id} value={b.id}>
                  {b.label}
                </option>
              ))}
            </Select>
          </div>
          <div className="grid w-40 gap-1.5">
            <Label htmlFor="quote-amount">Amount</Label>
            <Input
              id="quote-amount"
              inputMode="decimal"
              placeholder="e.g. 25000.00"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
            />
          </div>
          <div className="grid w-32 gap-1.5">
            <Label htmlFor="quote-currency">Currency</Label>
            <Select
              id="quote-currency"
              value={currency}
              onChange={(e) => setCurrency(e.target.value)}
            >
              <option value="NGN">NGN</option>
              <option value="USD">USD</option>
              <option value="KES">KES</option>
              <option value="GHS">GHS</option>
              <option value="ZAR">ZAR</option>
            </Select>
          </div>
          <Button type="submit" disabled={busy || !beneficiaries?.length}>
            {busy ? "Comparing…" : "Compare quotes"}
          </Button>
        </form>

        {error ? (
          <p className="mt-3 text-sm text-destructive">{error}</p>
        ) : null}

        {result ? (
          <div className="mt-4">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Rank</TableHead>
                  <TableHead>Provider</TableHead>
                  <TableHead>Transfer</TableHead>
                  <TableHead>Fee</TableHead>
                  <TableHead>Commission</TableHead>
                  <TableHead>Beneficiary receives</TableHead>
                  <TableHead
                    className={
                      result.currency === "NGN" ? "" : "pr-2 text-right"
                    }
                  >
                    Expires
                  </TableHead>
                  {result.currency === "NGN" ? (
                    <TableHead className="pr-2 text-right">Pay out</TableHead>
                  ) : null}
                </TableRow>
              </TableHeader>
              <TableBody>
                {result.ranked.length === 0 ? (
                  <TableEmpty colSpan={result.currency === "NGN" ? 8 : 7}>
                    No provider returned a price.
                  </TableEmpty>
                ) : (
                  result.ranked.map((fsp, i) => {
                    const q = quoteByFsp.get(fsp);
                    if (!q) return null;
                    return (
                      <TableRow key={fsp}>
                        <TableCell className="font-medium">
                          #{i + 1}
                          {result.best_fsp === fsp ? (
                            <>
                              {" "}
                              <Badge variant="secondary">best</Badge>
                            </>
                          ) : null}
                        </TableCell>
                        <TableCell className="font-medium">{fsp}</TableCell>
                        <TableCell>
                          {q.transfer_amount.amount} {q.transfer_amount.currency}
                        </TableCell>
                        <TableCell>
                          {q.fees_disclosed && q.payee_fsp_fee
                            ? `${q.payee_fsp_fee.amount}`
                            : "undisclosed"}
                        </TableCell>
                        <TableCell>
                          {q.fees_disclosed && q.payee_fsp_commission
                            ? `${q.payee_fsp_commission.amount}`
                            : "undisclosed"}
                        </TableCell>
                        <TableCell className="font-medium">
                          {moneyStr(q.receive_amount_cents, result.currency)}
                        </TableCell>
                        <TableCell
                          className={
                            result.currency === "NGN"
                              ? "text-xs text-muted-foreground"
                              : "pr-2 text-right text-xs text-muted-foreground"
                          }
                        >
                          {q.expiration
                            ? new Date(q.expiration).toLocaleString()
                            : "—"}
                        </TableCell>
                        {result.currency === "NGN" ? (
                          <TableCell className="pr-2 text-right">
                            <Button
                              size="sm"
                              variant={
                                result.best_fsp === fsp ? "default" : "secondary"
                              }
                              disabled={payingFsp !== null}
                              onClick={() => void payVia(fsp)}
                            >
                              {payingFsp === fsp
                                ? "Executing…"
                                : `Pay out via ${fsp}`}
                            </Button>
                          </TableCell>
                        ) : null}
                      </TableRow>
                    );
                  })
                )}
              </TableBody>
            </Table>
            {result.errors.length > 0 ? (
              <div className="mt-3 rounded-md border border-border p-3">
                <p className="text-sm font-medium">
                  Providers that could not give a price ({result.errors.length})
                </p>
                <ul className="mt-1 list-disc pl-5 text-sm text-muted-foreground">
                  {result.errors.map((e) => (
                    <li key={e.fsp_id}>
                      <span className="font-medium">{e.fsp_id}</span>: {e.error}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {payOutcome ? (
              <p
                className={`mt-3 text-sm ${payOutcome.ok ? "text-green-700 dark:text-green-400" : "text-destructive"}`}
              >
                {payOutcome.message}
              </p>
            ) : null}
            <p className="mt-2 text-xs text-muted-foreground">
              Compared {result.quotes.length + result.errors.length} provider(s) at{" "}
              {new Date(result.generated_at).toLocaleString()}.
              {result.currency === "NGN"
                ? " Paying out asks the chosen provider for a fresh price first."
                : " Only naira payouts can be sent; this comparison is for information."}
            </p>
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

export function ReconciliationCard({ orgSlug }: { orgSlug: string }) {
  const [report, setReport] = React.useState<ReconciliationReport | null>(
    null,
  );
  const [unavailable, setUnavailable] = React.useState<string | null>(null);

  const load = React.useCallback(async () => {
    setUnavailable(null);
    try {
      const data = await api.get<ReconciliationReport>(
        `/api/payments/v1/reconciliation/report?tenant_id=${encodeURIComponent(orgSlug)}`,
      );
      setReport(data);
    } catch (e) {
      setReport(null);
      setUnavailable(
        e instanceof ApiError
          ? e.message
          : "Payments service unreachable.",
      );
    }
  }, [orgSlug]);

  React.useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card className="mt-6">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <ShieldCheck className="h-4 w-4" /> Payout check
        </CardTitle>
        <CardDescription>
          Your balances compared with the payouts you have made, so nothing goes missing.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {unavailable ? (
          <p className="text-sm text-muted-foreground">
            The payout check is not available just now.
          </p>
        ) : report === null ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : (
          <div className="grid grid-cols-[minmax(0,1fr)] gap-4">
            <div className="min-w-0">
              <p className="mb-2 text-sm font-medium">Checks</p>
              <ul className="grid gap-1.5">
                {report.checks.map((c) => (
                  <li key={c.id} className="flex items-start gap-2 text-sm">
                    <Badge
                      variant={
                        c.severity === "warn" ? "warning" : "secondary"
                      }
                    >
                      {c.severity === "warn" ? "Check" : "Note"}
                    </Badge>
                    <span className="text-muted-foreground">{plainCheck(c, report.payout_attempts.reserved_cents)}</span>
                  </li>
                ))}
              </ul>
            </div>

            <div>
              <p className="mb-2 text-sm font-medium">Ledger accounts</p>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Account</TableHead>
                    <TableHead>Posted net</TableHead>
                    <TableHead className="pr-2 text-right">
                      Pending net
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {report.ledger.accounts.length === 0 ? (
                    <TableEmpty colSpan={3}>
                      No ledger accounts yet.
                    </TableEmpty>
                  ) : (
                    report.ledger.accounts.map((a) => (
                      <TableRow key={a.account}>
                        <TableCell>{ledgerAccountLabel(a.account)}</TableCell>
                        <TableCell>
                          {formatMoney(a.posted_net, "NGN")}
                        </TableCell>
                        <TableCell className="pr-2 text-right">
                          {formatMoney(a.pending_net, "NGN")}
                        </TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            </div>

            <div>
              <p className="mb-2 text-sm font-medium">
                Payouts by status (set aside for payouts in progress:{" "}
                {formatMoney(report.payout_attempts.reserved_cents, "NGN")})
              </p>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Status</TableHead>
                    <TableHead>Count</TableHead>
                    <TableHead className="pr-2 text-right">Amount</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {report.payout_attempts.by_state.length === 0 ? (
                    <TableEmpty colSpan={3}>
                      No payouts yet.
                    </TableEmpty>
                  ) : (
                    report.payout_attempts.by_state.map((r) => (
                      <TableRow key={r.state}>
                        <TableCell className="font-medium">{payoutStateLabel(r.state)}</TableCell>
                        <TableCell>{r.count}</TableCell>
                        <TableCell className="pr-2 text-right">
                          {formatMoney(r.amount_cents, "NGN")}
                        </TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            </div>

            {report.payout_attempts.in_flight.length > 0 ? (
              <div>
                <p className="mb-2 text-sm font-medium">
                  Payouts in progress (oldest first)
                </p>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Reference</TableHead>
                      <TableHead>Status</TableHead>
                      <TableHead>Provider</TableHead>
                      <TableHead>Amount</TableHead>
                      <TableHead className="pr-2 text-right">
                        Created
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {report.payout_attempts.in_flight.map((a) => (
                      <TableRow key={a.payout_id}>
                        <TableCell className="text-xs">{shortRef(a.payout_id)}</TableCell>
                        <TableCell>{payoutStateLabel(a.state)}</TableCell>
                        <TableCell>
                          {a.dfsp_fsp_id ? (
                            <Badge variant="secondary">{a.dfsp_fsp_id}</Badge>
                          ) : (
                            <span className="text-xs text-muted-foreground">
                              Standard transfer
                            </span>
                          )}
                        </TableCell>
                        <TableCell>
                          {formatMoney(a.amount_cents, a.currency)}
                        </TableCell>
                        <TableCell className="pr-2 text-right text-xs text-muted-foreground">
                          {new Date(a.created_at).toLocaleString()}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : null}

            <div>
              <Button variant="secondary" onClick={() => void load()}>
                Refresh
              </Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

/** 2027-01-01: the payments service's check messages are written for engineers; say them plainly by their id. */
function plainCheck(c: ReconCheck, reservedCents: number): string {
  const count = Number((c.message.match(/^(\d+)/) ?? [])[1] ?? 0);
  switch (c.id) {
    case "pending_approvals":
      return `${count} payout(s) waiting for your approval. The money is set aside; nothing is sent until you approve.`;
    case "unknown_attempts":
      return `${count} payout(s) have no final answer from the bank yet. They are checked again automatically; contact support if this stays.`;
    case "reserved_within_pending":
      return c.severity === "warn"
        ? "The money set aside for payouts is more than your pending revenue. Please contact support."
        : `Payouts in progress hold ${formatMoney(reservedCents, "NGN")} of your pending revenue, as expected.`;
    default:
      return c.message.replace(/\s*\([^)]*\/v1\/[^)]*\)/g, "").replace(/\btenant\b/g, "business");
  }
}
