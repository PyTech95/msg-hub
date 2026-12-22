import React, { useEffect, useState } from "react";
import api from "@/lib/api";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter, DialogDescription } from "@/components/ui/dialog";
import { Switch } from "@/components/ui/switch";
import { Badge } from "@/components/ui/badge";
import {
  Plus, Building2, Trash2, Users, MessageSquare, IndianRupee, KeyRound, Eye, Copy,
  RefreshCw, AlertTriangle, CheckCircle2, Loader2,
} from "lucide-react";
import { toast } from "sonner";

const blank = { name: "", admin_email: "", admin_password: "", admin_name: "" };
const MIN_PASSWORD = 8;

const rupees = (paise) => `₹${((paise || 0) / 100).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const when = (ts) => (ts ? new Date(ts).toLocaleString() : "—");
const errText = (err, fallback) => {
  const d = err?.response?.data?.detail;
  return typeof d === "string" ? d : fallback;
};

// Letters and digits that are hard to mix up when read out over the phone (no O/0, l/1/I).
const PW_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ";
const PW_LOWER = "abcdefghijkmnpqrstuvwxyz";
const PW_DIGIT = "23456789";
const PW_SYMBOL = "#@%&*";

function randomBelow(n) {
  const limit = Math.floor(0x100000000 / n) * n;      // drop the uneven tail so every value is equally likely
  const box = new Uint32Array(1);
  do { window.crypto.getRandomValues(box); } while (box[0] >= limit);
  return box[0] % n;
}

function generatePassword(length = 14) {
  const pick = (set) => set[randomBelow(set.length)];
  const all = PW_UPPER + PW_LOWER + PW_DIGIT;
  const chars = [pick(PW_UPPER), pick(PW_LOWER), pick(PW_DIGIT), pick(PW_SYMBOL)];
  while (chars.length < length) chars.push(pick(all));
  for (let i = chars.length - 1; i > 0; i -= 1) {
    const j = randomBelow(i + 1);
    [chars[i], chars[j]] = [chars[j], chars[i]];
  }
  return chars.join("");
}

const SERVICE_STATE = {
  running: { label: "Running", dot: "bg-emerald-500", text: "text-emerald-700 dark:text-emerald-400" },
  setup: { label: "Set up, not running", dot: "bg-amber-500", text: "text-amber-700 dark:text-amber-400" },
  off: { label: "Not used", dot: "bg-zinc-300 dark:bg-zinc-600", text: "text-muted-foreground" },
};
const CHANNEL_NAME = { whatsapp: "WhatsApp", sms: "SMS", email: "Email", rcs: "RCS", voice: "Voice" };

function Stat({ label, value, testid }) {
  return (
    <div className="border border-border rounded-sm p-2">
      <div className="text-[9px] uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="text-sm font-bold" data-testid={testid}>{value}</div>
    </div>
  );
}

function Section({ title, children }) {
  return (
    <div className="space-y-2">
      <div className="text-[10px] uppercase tracking-[0.15em] text-muted-foreground">{title}</div>
      {children}
    </div>
  );
}

function CompanyDetails({ data }) {
  const { users, wallet, services, whatsapp, messages, campaigns, plan, window_days: days } = data;
  const channels = Object.entries(messages.channels || {});
  const lowBalance = wallet.balance_paise < wallet.low_balance_threshold_paise;
  return (
    <div className="space-y-5 text-sm" data-testid="company-details">
      <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
        <Stat label="Wallet balance" value={rupees(wallet.balance_paise)} testid="company-details-balance" />
        <Stat label="Logins" value={users.total} />
        <Stat label="Contacts" value={data.contacts} />
        <Stat label="Messages (all time)" value={messages.total} />
      </div>

      <Section title="Services">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
          {services.map((s) => {
            const st = SERVICE_STATE[s.state] || SERVICE_STATE.off;
            return (
              <div key={s.key} className="border border-border rounded-sm p-2 flex items-start gap-2" data-testid={`company-service-${s.key}`}>
                <span className={`mt-1.5 h-2 w-2 rounded-full shrink-0 ${st.dot}`} />
                <div className="min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-semibold">{s.name}</span>
                    <span className={`text-[10px] uppercase tracking-wide ${st.text}`}>{st.label}</span>
                  </div>
                  <div className="text-xs text-muted-foreground">{s.summary}</div>
                </div>
              </div>
            );
          })}
        </div>
      </Section>

      <Section title="WhatsApp numbers">
        {whatsapp.numbers.length === 0 ? (
          <div className="text-xs text-muted-foreground">
            {whatsapp.signup_pending ? "The company has started the signup with Meta but has not finished it." : "No number connected yet."}
          </div>
        ) : (
          <div className="border border-border rounded-sm overflow-x-auto">
            <table className="w-full text-xs">
              <thead className="bg-muted/50 text-left text-[10px] uppercase tracking-wide text-muted-foreground">
                <tr><th className="p-2">Number</th><th className="p-2">Name on WhatsApp</th><th className="p-2">Status</th><th className="p-2">Quality</th><th className="p-2">Connected by</th></tr>
              </thead>
              <tbody>
                {whatsapp.numbers.map((n) => (
                  <tr key={n.phone_number_id} className="border-t border-border">
                    <td className="p-2 font-mono whitespace-nowrap">
                      {n.display_phone_number || n.phone_number_id}
                      {n.is_primary && <Badge variant="outline" className="ml-2 rounded-sm text-[9px]">PRIMARY</Badge>}
                    </td>
                    <td className="p-2">{n.verified_name || "—"}</td>
                    <td className="p-2">
                      {n.live ? <span className="text-emerald-700 dark:text-emerald-400">Live</span>
                        : !n.is_active ? <span className="text-red-700 dark:text-red-400">Disabled</span>
                          : <span className="text-amber-700 dark:text-amber-400">Mock (test mode)</span>}
                    </td>
                    <td className="p-2">{n.quality_rating || "—"}</td>
                    <td className="p-2">{n.onboarded_via === "manual" ? "Typed in by hand" : "Meta signup"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title={`Sending, last ${days} days`}>
        {channels.length === 0 ? (
          <div className="text-xs text-muted-foreground">Nothing sent in the last {days} days.</div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
            {channels.map(([ch, v]) => (
              <div key={ch} className="border border-border rounded-sm p-2" data-testid={`company-sent-${ch}`}>
                <div className="font-semibold">{CHANNEL_NAME[ch] || ch}</div>
                <div className="text-xs text-muted-foreground">
                  {v.sent} sent · {v.delivered} delivered · <span className={v.failed ? "text-red-700 dark:text-red-400" : ""}>{v.failed} failed</span>
                </div>
              </div>
            ))}
          </div>
        )}
        <div className="text-xs text-muted-foreground">
          {messages.received} received from customers · last message {when(messages.last_message_at)} · {campaigns.total} campaigns ({campaigns.active} running or scheduled)
        </div>
      </Section>

      <Section title="Wallet">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
          <Stat label="Balance" value={rupees(wallet.balance_paise)} />
          <Stat label={`Added, ${days} days`} value={rupees(wallet.recharged_paise)} />
          <Stat label={`Spent, ${days} days`} value={rupees(wallet.spent_paise)} />
          <Stat label="Last recharge" value={wallet.last_recharge_at ? new Date(wallet.last_recharge_at).toLocaleDateString() : "Never"} />
        </div>
        {lowBalance && (
          <div className="flex items-center gap-2 text-xs text-amber-700 dark:text-amber-400">
            <AlertTriangle className="h-3.5 w-3.5" /> Balance is below this company's low-balance mark ({rupees(wallet.low_balance_threshold_paise)}).
          </div>
        )}
        {plan && <div className="text-xs text-muted-foreground">Plan: {plan.name || "—"}{plan.billing_cycle ? ` (${plan.billing_cycle})` : ""}{plan.expires_at ? `, until ${new Date(plan.expires_at).toLocaleDateString()}` : ""}</div>}
      </Section>

      <Section title="Logins">
        {users.admin ? (
          <div className="text-xs">
            <span className="font-mono">{users.admin.email}</span>
            <span className="text-muted-foreground"> · admin · last login {when(users.admin.last_login_at)}</span>
            {users.admin.two_factor_enabled && <Badge variant="outline" className="ml-2 rounded-sm text-[9px]">2-STEP LOGIN ON</Badge>}
          </div>
        ) : (
          <div className="text-xs text-amber-700 dark:text-amber-400">This company has no admin login.</div>
        )}
        <div className="text-xs text-muted-foreground">
          {Object.entries(users.by_role).map(([role, n]) => `${n} ${role}`).join(" · ") || "No users"} · anyone last logged in {when(users.last_login_at)}
        </div>
      </Section>
    </div>
  );
}

export default function Companies() {
  const [items, setItems] = useState([]);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState(blank);
  const [saving, setSaving] = useState(false);

  const [detail, setDetail] = useState(null);            // company whose details are open
  const [overview, setOverview] = useState(null);        // its GET /companies/{id}/overview
  const [overviewError, setOverviewError] = useState("");

  const [cred, setCred] = useState(null);                // company whose login is being changed
  const [credForm, setCredForm] = useState({ email: "", password: "" });
  const [credSaving, setCredSaving] = useState(false);
  const [credDone, setCredDone] = useState(null);        // { email, password, twoFactor } shown once after saving

  const [delTarget, setDelTarget] = useState(null);      // company waiting for its name to be typed
  const [delText, setDelText] = useState("");
  const [delBalance, setDelBalance] = useState(null);    // wallet paise, null while loading or unknown
  const [deleting, setDeleting] = useState(false);

  const load = () => api.get("/companies").then(r => setItems(r.data)).catch(() => {});
  useEffect(() => { load(); }, []);

  const save = async (e) => {
    e.preventDefault();
    setSaving(true);
    try {
      await api.post("/companies", form);
      toast.success(`Company "${form.name}" created — admin can log in now`);
      setOpen(false); setForm(blank); load();
    } catch (err) { toast.error(errText(err, "Failed")); }
    finally { setSaving(false); }
  };

  const toggleActive = async (c) => {
    try {
      await api.patch(`/companies/${c.id}`, { is_active: !c.is_active });
      toast.success(c.is_active ? "Company deactivated (logins blocked)" : "Company activated");
      load();
    } catch (err) { toast.error(errText(err, "Failed")); }
  };

  const copy = (text, label) => {
    navigator.clipboard.writeText(text).then(() => toast.success(`${label} copied`)).catch(() => toast.error("Could not copy"));
  };

  // ── details ──
  const openDetails = async (c) => {
    setDetail(c); setOverview(null); setOverviewError("");
    try {
      const { data } = await api.get(`/companies/${c.id}/overview`);
      setOverview(data);
    } catch (err) { setOverviewError(errText(err, "Could not load the details")); }
  };

  // ── change login ──
  const openCred = (c) => {
    setCred(c); setCredDone(null);
    setCredForm({ email: c.admin_email || "", password: "" });
  };
  const closeCred = () => { setCred(null); setCredDone(null); setCredForm({ email: "", password: "" }); };

  const saveCred = async (e) => {
    e.preventDefault();
    const email = credForm.email.trim().toLowerCase();
    const body = {};
    if (email && email !== (cred.admin_email || "").toLowerCase()) body.email = email;
    if (credForm.password) body.password = credForm.password;
    if (!body.email && !body.password) { toast.error("Change the email or enter a new password"); return; }
    setCredSaving(true);
    try {
      const { data } = await api.post(`/companies/${cred.id}/admin-credentials`, body);
      setCredDone({ email: data.email, password: body.password || "", twoFactor: !!data.two_factor_enabled });
      setCredForm({ email: data.email, password: "" });
      load();
    } catch (err) { toast.error(errText(err, "Could not change the login")); }
    finally { setCredSaving(false); }
  };

  // ── delete, in two steps ──
  const openDelete = (c) => {
    setDelTarget(c); setDelText(""); setDelBalance(null);
    api.get(`/companies/${c.id}/overview`).then(r => setDelBalance(r.data?.wallet?.balance_paise ?? 0)).catch(() => {});
  };
  const delNameMatches = !!delTarget && delText.trim().toLowerCase() === (delTarget.name || "").trim().toLowerCase();

  const confirmDelete = async (e) => {
    e.preventDefault();
    if (!delNameMatches || deleting) return;
    setDeleting(true);
    try {
      await api.delete(`/companies/${delTarget.id}`);
      toast.success(`"${delTarget.name}" deleted`);
      setDelTarget(null); setDelText(""); load();
    } catch (err) { toast.error(errText(err, "Could not delete")); }
    finally { setDeleting(false); }
  };

  return (
    <div className="space-y-4" data-testid="companies-page">
      <div className="flex items-end justify-between flex-wrap gap-3">
        <div>
          <div className="text-[10px] uppercase tracking-[0.15em] text-muted-foreground">SaaS Tenants</div>
          <h1 className="text-3xl font-black tracking-tighter">Companies</h1>
          <p className="text-xs text-muted-foreground mt-1">Each company gets a fresh, isolated workspace — own contacts, templates, campaigns and billing. They can never see other tenants' data. Click a company to see what it uses.</p>
        </div>
        <Button className="rounded-sm gap-2" onClick={() => setOpen(true)} data-testid="add-company-button"><Plus className="h-4 w-4" /> Add Company</Button>
      </div>

      {items.length === 0 && (
        <div className="border border-dashed border-border rounded-sm p-10 text-center text-sm text-muted-foreground" data-testid="companies-empty">
          <Building2 className="h-8 w-8 mx-auto mb-2 opacity-40" />
          No companies yet. Add your first client company to start selling tezsandesh as a service.
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
        {items.map(c => (
          <Card key={c.id} className="rounded-sm shadow-none" data-testid={`company-card-${c.id}`}>
            <CardContent className="p-4 space-y-3">
              <div role="button" tabIndex={0} onClick={() => openDetails(c)} title="See what this company uses"
                onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDetails(c); } }}
                className="cursor-pointer space-y-3 rounded-sm hover:bg-muted/40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-orange-500 -m-1 p-1"
                data-testid={`company-open-${c.id}`}>
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <Building2 className="h-4 w-4 text-orange-500 shrink-0" />
                    <span className="font-semibold truncate">{c.name}</span>
                  </div>
                  {c.is_active !== false
                    ? <Badge variant="outline" className="rounded-sm text-[10px] border-emerald-300 text-emerald-700">ACTIVE</Badge>
                    : <Badge variant="outline" className="rounded-sm text-[10px] border-red-300 text-red-700">DEACTIVATED</Badge>}
                </div>
                <div className="text-xs text-muted-foreground font-mono truncate">{c.admin_email}</div>
                <div className="grid grid-cols-4 gap-2 text-center">
                  <div className="border border-border rounded-sm p-2">
                    <Users className="h-3 w-3 mx-auto text-muted-foreground" />
                    <div className="text-sm font-bold" data-testid={`company-users-${c.id}`}>{c.stats?.users ?? 0}</div>
                    <div className="text-[9px] uppercase text-muted-foreground">Users</div>
                  </div>
                  <div className="border border-border rounded-sm p-2">
                    <Users className="h-3 w-3 mx-auto text-muted-foreground" />
                    <div className="text-sm font-bold">{c.stats?.contacts ?? 0}</div>
                    <div className="text-[9px] uppercase text-muted-foreground">Contacts</div>
                  </div>
                  <div className="border border-border rounded-sm p-2">
                    <MessageSquare className="h-3 w-3 mx-auto text-muted-foreground" />
                    <div className="text-sm font-bold">{c.stats?.messages ?? 0}</div>
                    <div className="text-[9px] uppercase text-muted-foreground">Msgs</div>
                  </div>
                  <div className="border border-border rounded-sm p-2">
                    <IndianRupee className="h-3 w-3 mx-auto text-muted-foreground" />
                    <div className="text-sm font-bold" data-testid={`company-usage-${c.id}`}>₹{c.usage?.amount ?? 0}</div>
                    <div className="text-[9px] uppercase text-muted-foreground">Usage</div>
                  </div>
                </div>
              </div>
              <div className="flex items-center justify-between flex-wrap pt-1 gap-2">
                <div className="flex items-center gap-2">
                  <Switch checked={c.is_active !== false} onCheckedChange={() => toggleActive(c)} data-testid={`company-active-switch-${c.id}`} />
                  <span className="text-xs text-muted-foreground">Login access</span>
                </div>
                <div className="flex items-center gap-1">
                  <Button variant="ghost" size="sm" className="rounded-sm gap-1 text-xs" onClick={() => openDetails(c)} data-testid={`company-details-button-${c.id}`}>
                    <Eye className="h-3 w-3" /> Details
                  </Button>
                  <Button variant="ghost" size="sm" className="rounded-sm gap-1 text-xs" onClick={() => openCred(c)} data-testid={`company-login-button-${c.id}`}>
                    <KeyRound className="h-3 w-3" /> Login
                  </Button>
                  <Button variant="ghost" size="sm" className="text-red-600 rounded-sm" onClick={() => openDelete(c)} title="Delete this company" aria-label={`Delete ${c.name}`} data-testid={`delete-company-${c.id}`}>
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </div>
              </div>
            </CardContent>
          </Card>
        ))}
      </div>

      {/* Add company */}
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="rounded-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2"><Building2 className="h-4 w-4" /> Add Company</DialogTitle>
            <DialogDescription>Creates a fresh isolated workspace + a company admin login. Share the credentials with your client.</DialogDescription>
          </DialogHeader>
          <form onSubmit={save} className="space-y-3">
            <div><Label>Company Name</Label><Input required value={form.name} onChange={e=>setForm({...form,name:e.target.value})} className="rounded-sm" placeholder="e.g. Sharma Traders" data-testid="company-name-input" /></div>
            <div className="grid grid-cols-2 gap-3">
              <div><Label>Admin Name</Label><Input value={form.admin_name} onChange={e=>setForm({...form,admin_name:e.target.value})} className="rounded-sm" placeholder="Optional" data-testid="company-admin-name-input" /></div>
              <div><Label>Admin Email</Label><Input required type="email" value={form.admin_email} onChange={e=>setForm({...form,admin_email:e.target.value})} className="rounded-sm" data-testid="company-admin-email-input" /></div>
            </div>
            <div><Label>Admin Password</Label><Input required type="text" minLength={6} value={form.admin_password} onChange={e=>setForm({...form,admin_password:e.target.value})} className="rounded-sm font-mono" placeholder="Min 6 characters" data-testid="company-admin-password-input" /></div>
            <DialogFooter>
              <Button type="submit" disabled={saving} className="rounded-sm" data-testid="save-company-button">{saving ? "Creating…" : "Create Company"}</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Details */}
      <Dialog open={!!detail} onOpenChange={(o) => { if (!o) { setDetail(null); setOverview(null); } }}>
        <DialogContent className="rounded-sm max-w-3xl max-h-[88vh] overflow-y-auto" data-testid="company-details-dialog">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 flex-wrap">
              <Building2 className="h-4 w-4 text-orange-500" /> {detail?.name}
              {detail && (detail.is_active !== false
                ? <Badge variant="outline" className="rounded-sm text-[10px] border-emerald-300 text-emerald-700">ACTIVE</Badge>
                : <Badge variant="outline" className="rounded-sm text-[10px] border-red-300 text-red-700">DEACTIVATED</Badge>)}
            </DialogTitle>
            <DialogDescription>
              <span className="font-mono">{detail?.admin_email}</span> · added {detail?.created_at ? new Date(detail.created_at).toLocaleDateString() : "—"}
            </DialogDescription>
          </DialogHeader>
          {overviewError && <div className="text-sm text-red-700 dark:text-red-400" data-testid="company-details-error">{overviewError}</div>}
          {!overview && !overviewError && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground py-6" data-testid="company-details-loading"><Loader2 className="h-4 w-4 animate-spin" /> Loading…</div>
          )}
          {overview && <CompanyDetails data={overview} />}
          <DialogFooter>
            <Button variant="outline" className="rounded-sm gap-2" onClick={() => { const c = detail; setDetail(null); setOverview(null); openCred(c); }} data-testid="company-details-login-button">
              <KeyRound className="h-3.5 w-3.5" /> Change login
            </Button>
            <Button className="rounded-sm" onClick={() => { setDetail(null); setOverview(null); }}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Change login */}
      <Dialog open={!!cred} onOpenChange={(o) => { if (!o) closeCred(); }}>
        <DialogContent className="rounded-sm" data-testid="company-login-dialog">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2"><KeyRound className="h-4 w-4" /> Login of {cred?.name}</DialogTitle>
            <DialogDescription>
              {credDone ? "Saved. Share the new login with your client." : "Change the admin's email, set a new password, or both. Saving signs this user out everywhere."}
            </DialogDescription>
          </DialogHeader>
          {credDone ? (
            <div className="space-y-3" data-testid="company-login-done">
              <div className="flex items-center gap-2 text-sm text-emerald-700 dark:text-emerald-400"><CheckCircle2 className="h-4 w-4" /> Login updated</div>
              <div className="border border-border rounded-sm divide-y divide-border text-sm">
                <div className="flex items-center justify-between gap-2 p-2">
                  <div className="min-w-0"><div className="text-[10px] uppercase text-muted-foreground">Email</div><div className="font-mono truncate" data-testid="company-login-done-email">{credDone.email}</div></div>
                  <Button type="button" variant="ghost" size="sm" className="rounded-sm" onClick={() => copy(credDone.email, "Email")}><Copy className="h-3.5 w-3.5" /></Button>
                </div>
                <div className="flex items-center justify-between gap-2 p-2">
                  <div className="min-w-0"><div className="text-[10px] uppercase text-muted-foreground">Password</div>
                    <div className="font-mono break-all" data-testid="company-login-done-password">{credDone.password || "Not changed"}</div></div>
                  {credDone.password && <Button type="button" variant="ghost" size="sm" className="rounded-sm" onClick={() => copy(credDone.password, "Password")}><Copy className="h-3.5 w-3.5" /></Button>}
                </div>
              </div>
              {credDone.password && <div className="text-xs text-muted-foreground">The password is not shown again after you close this box.</div>}
              {credDone.twoFactor && (
                <div className="flex items-start gap-2 text-xs text-amber-700 dark:text-amber-400">
                  <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" /> This user has 2-step login on. They still need the code from their authenticator app.
                </div>
              )}
              <DialogFooter>
                {credDone.password && (
                  <Button type="button" variant="outline" className="rounded-sm gap-2" onClick={() => copy(`Email: ${credDone.email}\nPassword: ${credDone.password}`, "Login")} data-testid="company-login-copy-both">
                    <Copy className="h-3.5 w-3.5" /> Copy both
                  </Button>
                )}
                <Button type="button" className="rounded-sm" onClick={closeCred} data-testid="company-login-close">Done</Button>
              </DialogFooter>
            </div>
          ) : (
            <form onSubmit={saveCred} className="space-y-3">
              <div>
                <Label>Login email</Label>
                <Input required type="email" value={credForm.email} onChange={e => setCredForm({ ...credForm, email: e.target.value })} className="rounded-sm font-mono" data-testid="company-login-email-input" />
              </div>
              <div>
                <Label>New password</Label>
                <div className="flex gap-2">
                  <Input type="text" autoComplete="off" minLength={MIN_PASSWORD} maxLength={72} value={credForm.password} onChange={e => setCredForm({ ...credForm, password: e.target.value })}
                    className="rounded-sm font-mono" placeholder="Leave empty to keep the current one" data-testid="company-login-password-input" />
                  <Button type="button" variant="outline" className="rounded-sm gap-2 shrink-0" onClick={() => setCredForm({ ...credForm, password: generatePassword() })} data-testid="company-login-generate">
                    <RefreshCw className="h-3.5 w-3.5" /> Generate
                  </Button>
                </div>
                <div className="text-[11px] text-muted-foreground mt-1">At least {MIN_PASSWORD} characters.</div>
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" className="rounded-sm" onClick={closeCred}>Cancel</Button>
                <Button type="submit" disabled={credSaving} className="rounded-sm" data-testid="company-login-save">{credSaving ? "Saving…" : "Save login"}</Button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>

      {/* Delete, step two: type the name */}
      <Dialog open={!!delTarget} onOpenChange={(o) => { if (!o && !deleting) { setDelTarget(null); setDelText(""); } }}>
        <DialogContent className="rounded-sm" data-testid="delete-company-dialog">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-red-700 dark:text-red-400"><AlertTriangle className="h-4 w-4" /> Delete {delTarget?.name}?</DialogTitle>
            <DialogDescription>This cannot be undone. To only stop the company from logging in, close this box and turn off Login access instead.</DialogDescription>
          </DialogHeader>
          <form onSubmit={confirmDelete} className="space-y-3">
            <div className="border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 rounded-sm p-3 text-xs space-y-1" data-testid="delete-company-impact">
              <div className="font-semibold">This will be deleted for good:</div>
              <div>{delTarget?.stats?.users ?? 0} logins · {delTarget?.stats?.contacts ?? 0} contacts · {delTarget?.stats?.messages ?? 0} messages · {delTarget?.stats?.campaigns ?? 0} campaigns</div>
              <div>Its templates, lists, bills, WhatsApp number settings and wallet history</div>
              <div className={delBalance > 0 ? "font-semibold text-red-700 dark:text-red-400" : ""} data-testid="delete-company-balance">
                Wallet balance: {delBalance === null ? "checking…" : rupees(delBalance)}{delBalance > 0 ? " — this money will be gone from the software" : ""}
              </div>
            </div>
            <div>
              <Label>Type the company name to confirm: <span className="font-mono font-semibold">{delTarget?.name}</span></Label>
              <Input autoComplete="off" value={delText} onChange={e => setDelText(e.target.value)} className="rounded-sm" placeholder={delTarget?.name || ""} data-testid="delete-company-confirm-input" />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" className="rounded-sm" disabled={deleting} onClick={() => { setDelTarget(null); setDelText(""); }} data-testid="delete-company-cancel">Cancel</Button>
              <Button type="submit" disabled={!delNameMatches || deleting} className="rounded-sm bg-red-600 hover:bg-red-700 text-white" data-testid="delete-company-confirm-button">
                {deleting ? "Deleting…" : "Delete this company"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
