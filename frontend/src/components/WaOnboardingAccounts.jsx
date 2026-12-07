import React, { useCallback, useEffect, useState } from "react";
import api from "@/lib/api";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { AlertTriangle, CheckCircle2, PlugZap, RefreshCw, RotateCcw, UserPlus } from "lucide-react";
import { toast } from "sonner";

const STATUS_STYLE = {
  assigned: "border-emerald-300 text-emerald-700",
  unassigned: "border-amber-300 text-amber-700",
  processing: "border-blue-300 text-blue-700",
  failed: "border-red-300 text-red-700",
};

/**
 * Super Admin: WhatsApp accounts that clients connected through Meta's hosted
 * onboarding link. Accounts that could not be matched to a company wait here
 * as "unassigned" until they are assigned by hand.
 */
export default function WaOnboardingAccounts() {
  const [accounts, setAccounts] = useState(null);
  const [companies, setCompanies] = useState([]);
  const [config, setConfig] = useState(null);
  const [loading, setLoading] = useState(false);
  const [pick, setPick] = useState({});        // waba_id -> company_id chosen in the dropdown
  const [busy, setBusy] = useState("");        // waba_id currently being assigned / retried
  const [manual, setManual] = useState({ waba_id: "", owner_business_id: "" });
  const [adding, setAdding] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [acc, comp, cfg] = await Promise.all([
        api.get("/whatsapp/onboarding/accounts"),
        api.get("/companies"),
        api.get("/whatsapp/onboarding/config"),
      ]);
      setAccounts(acc.data || []);
      setCompanies(comp.data || []);
      setConfig(cfg.data || null);
    } catch (err) {
      setAccounts([]);
      toast.error(err.response?.data?.detail || "Failed to load WhatsApp onboarding accounts");
    } finally { setLoading(false); }
  }, []);
  useEffect(() => { load(); }, [load]);

  const assign = async (wabaId) => {
    const companyId = pick[wabaId];
    if (!companyId) { toast.error("Choose a company first"); return; }
    setBusy(wabaId);
    try {
      await api.post(`/whatsapp/onboarding/accounts/${encodeURIComponent(wabaId)}/assign`, { company_id: companyId });
      toast.success("WhatsApp account assigned");
      await load();
    } catch (err) {
      toast.error(err.response?.data?.detail || "Assign failed");
    } finally { setBusy(""); }
  };

  const retry = async (wabaId) => {
    setBusy(wabaId);
    try {
      const { data } = await api.post(`/whatsapp/onboarding/accounts/${encodeURIComponent(wabaId)}/retry`);
      if (data?.last_error) toast.error(data.last_error);
      else toast.success("Onboarding re-run finished");
      await load();
    } catch (err) {
      toast.error(err.response?.data?.detail || "Retry failed");
    } finally { setBusy(""); }
  };

  const addManually = async (e) => {
    e.preventDefault();
    setAdding(true);
    try {
      const { data } = await api.post("/whatsapp/onboarding/accounts", {
        waba_id: manual.waba_id.trim(), owner_business_id: manual.owner_business_id.trim(),
      });
      if (data?.last_error) toast.error(data.last_error);
      else toast.success("Account fetched from Meta");
      setManual({ waba_id: "", owner_business_id: "" });
      await load();
    } catch (err) {
      toast.error(err.response?.data?.detail || "Could not fetch this account");
    } finally { setAdding(false); }
  };

  return (
    <Card className="rounded-sm shadow-none" data-testid="wa-onboarding-accounts-card">
      <CardContent className="p-4 space-y-3">
        <div className="flex items-center justify-between flex-wrap gap-2">
          <div>
            <div className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-2">
              <PlugZap className="h-3.5 w-3.5" /> Accounts connected through Meta
            </div>
            <div className="text-[11px] text-muted-foreground mt-0.5">
              When a client finishes Meta&apos;s onboarding link, their WhatsApp account appears here. It is attached to a company
              automatically when the number matches the one the Company Admin entered. Otherwise assign it below.
            </div>
          </div>
          <Button type="button" variant="outline" size="sm" onClick={load} disabled={loading} className="rounded-sm gap-1" data-testid="wa-onboarding-refresh">
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /> Refresh
          </Button>
        </div>

        {config && !config.enabled && (
          <div className="p-2 rounded-sm border border-amber-300 bg-amber-50 dark:bg-amber-900/20 text-xs flex items-start gap-2" data-testid="wa-onboarding-config-warning">
            <AlertTriangle className="h-4 w-4 text-amber-600 shrink-0 mt-0.5" />
            <div>
              Onboarding cannot complete until the backend is configured. Missing: <strong>{(config.missing || []).join(", ") || "unknown"}</strong>.
            </div>
          </div>
        )}
        {config && config.enabled && !config.signup_url && (
          <div className="text-[11px] text-muted-foreground" data-testid="wa-onboarding-url-hint">
            <code className="bg-muted px-1 rounded">META_EMBEDDED_SIGNUP_URL</code> is not set on the backend. Company Admins will use the link built into the frontend, if one was set at build time.
          </div>
        )}

        {accounts && accounts.length === 0 && (
          <div className="text-xs text-muted-foreground p-3 border border-dashed rounded-sm text-center" data-testid="wa-onboarding-empty">
            No client has connected a WhatsApp account through Meta&apos;s link yet.
          </div>
        )}

        {accounts && accounts.length > 0 && (
          <div className="border rounded-sm overflow-x-auto" data-testid="wa-onboarding-list">
            <table className="w-full text-xs">
              <thead>
                <tr className="bg-muted/40">
                  <th className="text-left p-2 font-medium">Number</th>
                  <th className="text-left p-2 font-medium">WABA ID</th>
                  <th className="text-left p-2 font-medium">Status</th>
                  <th className="text-left p-2 font-medium">Company</th>
                  <th className="text-left p-2 font-medium">Action</th>
                </tr>
              </thead>
              <tbody>
                {accounts.map(a => (
                  <tr key={a.waba_id} className="border-t align-top" data-testid={`wa-onboarding-row-${a.waba_id}`}>
                    <td className="p-2">
                      {(a.numbers || []).length === 0 && <span className="text-muted-foreground">—</span>}
                      {(a.numbers || []).map(n => (
                        <div key={n.phone_number_id} className="mb-1">
                          <div className="font-mono">{n.display_phone_number || n.phone_number_id}</div>
                          <div className="text-muted-foreground">{n.verified_name || "—"}</div>
                          {n.registered
                            ? <span className="text-emerald-700 inline-flex items-center gap-1"><CheckCircle2 className="h-3 w-3" /> registered</span>
                            : <span className="text-red-700" title={n.register_error}>not registered{n.register_error ? `: ${n.register_error}` : ""}</span>}
                        </div>
                      ))}
                    </td>
                    <td className="p-2 font-mono">{a.waba_id}</td>
                    <td className="p-2">
                      <Badge variant="outline" className={`rounded-sm text-[10px] ${STATUS_STYLE[a.status] || ""}`}>{(a.status || "").toUpperCase()}</Badge>
                      {a.last_error && <div className="text-red-700 mt-1 max-w-xs" data-testid={`wa-onboarding-error-${a.waba_id}`}>{a.last_error}</div>}
                      {!a.webhook_subscribed && a.status !== "failed" && a.status !== "processing" && (
                        <div className="text-amber-700 mt-1 max-w-xs">Webhook not subscribed{a.subscribe_error ? `: ${a.subscribe_error}` : ""}</div>
                      )}
                    </td>
                    <td className="p-2">
                      {a.company_name || (a.company_id ? <span className="font-mono">{a.company_id}</span> : <span className="text-muted-foreground">Unassigned</span>)}
                    </td>
                    <td className="p-2">
                      <div className="flex flex-wrap items-center gap-2">
                        {(a.status === "unassigned" || a.status === "assigned") && (
                          <>
                            <select
                              value={pick[a.waba_id] || ""}
                              onChange={e => setPick(p => ({ ...p, [a.waba_id]: e.target.value }))}
                              className="rounded-sm border bg-background px-2 h-8 text-xs"
                              data-testid={`wa-onboarding-company-select-${a.waba_id}`}
                            >
                              <option value="">{a.status === "assigned" ? "Move to…" : "Choose company…"}</option>
                              {companies.filter(c => c.id !== a.company_id).map(c => (
                                <option key={c.id} value={c.id}>{c.name}</option>
                              ))}
                            </select>
                            <Button type="button" size="sm" className="rounded-sm h-8 gap-1" disabled={busy === a.waba_id || !pick[a.waba_id]}
                              onClick={() => assign(a.waba_id)} data-testid={`wa-onboarding-assign-${a.waba_id}`}>
                              <UserPlus className="h-3.5 w-3.5" /> {a.status === "assigned" ? "Move" : "Assign"}
                            </Button>
                          </>
                        )}
                        <Button type="button" size="sm" variant="outline" className="rounded-sm h-8 gap-1" disabled={busy === a.waba_id}
                          onClick={() => retry(a.waba_id)} data-testid={`wa-onboarding-retry-${a.waba_id}`}>
                          <RotateCcw className="h-3.5 w-3.5" /> Re-run
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <form onSubmit={addManually} className="pt-1 space-y-2" data-testid="wa-onboarding-manual-form">
          <div className="text-[11px] text-muted-foreground">
            Missed the webhook? Fetch an account by its ids. Both are shown in the client&apos;s Meta Business settings.
          </div>
          <div className="grid grid-cols-1 md:grid-cols-[1fr_1fr_auto] gap-2 items-end">
            <div className="space-y-1">
              <Label className="text-xs">WABA ID</Label>
              <Input required value={manual.waba_id} onChange={e => setManual(m => ({ ...m, waba_id: e.target.value }))}
                className="rounded-sm font-mono" placeholder="123456789012345" data-testid="wa-onboarding-manual-waba" />
            </div>
            <div className="space-y-1">
              <Label className="text-xs">Client business portfolio ID</Label>
              <Input required value={manual.owner_business_id} onChange={e => setManual(m => ({ ...m, owner_business_id: e.target.value }))}
                className="rounded-sm font-mono" placeholder="987654321098765" data-testid="wa-onboarding-manual-business" />
            </div>
            <Button type="submit" variant="outline" disabled={adding} className="rounded-sm" data-testid="wa-onboarding-manual-submit">
              {adding ? "Fetching…" : "Fetch from Meta"}
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  );
}
