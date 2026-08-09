import React, { useEffect, useState } from "react";
import api from "@/lib/api";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogTrigger, DialogFooter } from "@/components/ui/dialog";
import { toast } from "sonner";
import { Plus, Trash2, Building2, Hash, FileText } from "lucide-react";

const STATUS = ({ s }) => {
  const cls = s === "approved" ? "border-emerald-300 text-emerald-700"
    : s === "rejected" ? "border-red-300 text-red-700"
    : "border-amber-300 text-amber-700";
  return <Badge variant="outline" className={`rounded-sm text-[10px] ${cls}`}>{s}</Badge>;
};

export default function DltCompliance() {
  const [entities, setEntities] = useState([]);
  const [headers, setHeaders] = useState([]);
  const [templates, setTemplates] = useState([]);

  const [openE, setOpenE] = useState(false);
  const [entForm, setEntForm] = useState({ entity_name: "", pe_id: "", principal_entity: "", status: "draft" });
  const [openH, setOpenH] = useState(false);
  const [hdrForm, setHdrForm] = useState({ entity_id: "", header: "", category: "T", status: "pending" });
  const [openT, setOpenT] = useState(false);
  const blankT = { header_id: "", template_id: "", template_name: "", template_text: "", category: "Transactional", variables: [], status: "pending" };
  const [tplForm, setTplForm] = useState(blankT);

  const load = async () => {
    const [e, h, t] = await Promise.all([
      api.get("/dlt/entities"), api.get("/dlt/headers"), api.get("/dlt/templates"),
    ]);
    setEntities(e.data); setHeaders(h.data); setTemplates(t.data);
  };
  useEffect(() => { load(); }, []);

  const createEntity = async () => {
    try { await api.post("/dlt/entities", entForm); toast.success("Entity added"); setOpenE(false); setEntForm({ entity_name: "", pe_id: "", principal_entity: "", status: "draft" }); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };
  const createHeader = async () => {
    try { await api.post("/dlt/headers", hdrForm); toast.success("Header added"); setOpenH(false); setHdrForm({ entity_id: "", header: "", category: "T", status: "pending" }); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };
  const createTemplate = async () => {
    try { await api.post("/dlt/templates", { ...tplForm, variables: tplForm.template_text.match(/\{\{(\w+)\}\}/g)?.map(v => v.slice(2, -2)) || [] }); toast.success("Template added"); setOpenT(false); setTplForm(blankT); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };
  const delEntity = async (id) => { if (!window.confirm("Delete entity + its headers + templates?")) return; await api.delete(`/dlt/entities/${id}`); toast.success("Deleted"); load(); };
  const delHeader = async (id) => { if (!window.confirm("Delete header + its templates?")) return; await api.delete(`/dlt/headers/${id}`); toast.success("Deleted"); load(); };
  const delTemplate = async (id) => { if (!window.confirm("Delete template?")) return; await api.delete(`/dlt/templates/${id}`); toast.success("Deleted"); load(); };

  return (
    <div className="space-y-4" data-testid="dlt-page">
      <div>
        <div className="text-[10px] uppercase tracking-[0.15em] text-muted-foreground">Compliance</div>
        <h1 className="text-3xl font-black tracking-tighter">DLT Registration</h1>
        <p className="text-xs text-muted-foreground mt-1">Manage your Principal Entity, Headers (Sender IDs) and content Templates as required by TRAI for Indian SMS traffic.</p>
      </div>

      <Tabs defaultValue="entities" className="w-full">
        <TabsList className="rounded-sm">
          <TabsTrigger value="entities" className="rounded-sm gap-1"><Building2 className="h-3 w-3" /> Entities</TabsTrigger>
          <TabsTrigger value="headers" className="rounded-sm gap-1"><Hash className="h-3 w-3" /> Headers</TabsTrigger>
          <TabsTrigger value="templates" className="rounded-sm gap-1"><FileText className="h-3 w-3" /> Templates</TabsTrigger>
        </TabsList>

        <TabsContent value="entities" className="space-y-3">
          <div className="flex justify-end">
            <Dialog open={openE} onOpenChange={setOpenE}>
              <DialogTrigger asChild><Button className="rounded-sm gap-2" data-testid="new-entity-button"><Plus className="h-4 w-4" /> New Entity</Button></DialogTrigger>
              <DialogContent className="rounded-sm">
                <DialogHeader><DialogTitle>Register Principal Entity</DialogTitle></DialogHeader>
                <div className="space-y-3">
                  <div><Label>Entity Name (Brand)</Label><Input value={entForm.entity_name} onChange={e => setEntForm({ ...entForm, entity_name: e.target.value })} className="rounded-sm" data-testid="entity-name" /></div>
                  <div><Label>Principal Entity Legal Name</Label><Input value={entForm.principal_entity} onChange={e => setEntForm({ ...entForm, principal_entity: e.target.value })} className="rounded-sm" data-testid="entity-legal" /></div>
                  <div><Label>PE ID (from your DLT operator)</Label><Input value={entForm.pe_id} onChange={e => setEntForm({ ...entForm, pe_id: e.target.value })} className="rounded-sm font-mono" data-testid="entity-peid" /></div>
                  <div><Label>Status</Label>
                    <select value={entForm.status} onChange={e => setEntForm({ ...entForm, status: e.target.value })} className="h-9 w-full px-3 rounded-sm border border-border bg-background text-sm">
                      <option value="draft">draft</option><option value="submitted">submitted</option><option value="approved">approved</option><option value="rejected">rejected</option>
                    </select>
                  </div>
                </div>
                <DialogFooter><Button onClick={createEntity} className="rounded-sm" data-testid="entity-create-button">Create</Button></DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
          <Card className="rounded-sm shadow-none"><div className="overflow-x-auto"><table className="w-full text-sm"><thead className="bg-muted/40"><tr className="text-left text-[10px] uppercase tracking-wider text-muted-foreground"><th className="px-3 py-2">Entity</th><th className="px-3 py-2">Principal</th><th className="px-3 py-2">PE ID</th><th className="px-3 py-2">Status</th><th className="px-3 py-2 text-right">Actions</th></tr></thead>
            <tbody>{entities.map(e => (<tr key={e.id} className="border-t border-border" data-testid={`entity-row-${e.id}`}>
              <td className="px-3 py-2 font-medium">{e.entity_name}</td>
              <td className="px-3 py-2 text-xs">{e.principal_entity}</td>
              <td className="px-3 py-2 font-mono text-xs">{e.pe_id}</td>
              <td className="px-3 py-2"><STATUS s={e.status} /></td>
              <td className="px-3 py-2 text-right"><Button variant="ghost" size="sm" className="rounded-sm text-red-600" onClick={() => delEntity(e.id)}><Trash2 className="h-3 w-3" /></Button></td>
            </tr>))}{entities.length === 0 && <tr><td colSpan={5} className="text-center text-muted-foreground py-10">No entities yet.</td></tr>}</tbody></table></div></Card>
        </TabsContent>

        <TabsContent value="headers" className="space-y-3">
          <div className="flex justify-end">
            <Dialog open={openH} onOpenChange={setOpenH}>
              <DialogTrigger asChild><Button className="rounded-sm gap-2" data-testid="new-header-button"><Plus className="h-4 w-4" /> New Header</Button></DialogTrigger>
              <DialogContent className="rounded-sm">
                <DialogHeader><DialogTitle>Register DLT Header</DialogTitle></DialogHeader>
                <div className="space-y-3">
                  <div><Label>Entity</Label>
                    <select value={hdrForm.entity_id} onChange={e => setHdrForm({ ...hdrForm, entity_id: e.target.value })} className="h-9 w-full px-3 rounded-sm border border-border bg-background text-sm" data-testid="header-entity">
                      <option value="">Choose entity…</option>{entities.map(e => <option key={e.id} value={e.id}>{e.entity_name}</option>)}
                    </select>
                  </div>
                  <div><Label>Header (Sender ID)</Label><Input value={hdrForm.header} onChange={e => setHdrForm({ ...hdrForm, header: e.target.value.toUpperCase() })} maxLength={11} className="rounded-sm font-mono uppercase" data-testid="header-value" /></div>
                  <div><Label>Category</Label>
                    <select value={hdrForm.category} onChange={e => setHdrForm({ ...hdrForm, category: e.target.value })} className="h-9 w-full px-3 rounded-sm border border-border bg-background text-sm">
                      <option value="T">T — Transactional</option><option value="P">P — Promotional</option><option value="M">M — Marketing</option>
                    </select>
                  </div>
                </div>
                <DialogFooter><Button onClick={createHeader} className="rounded-sm" data-testid="header-create-button">Create</Button></DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
          <Card className="rounded-sm shadow-none"><div className="overflow-x-auto"><table className="w-full text-sm"><thead className="bg-muted/40"><tr className="text-left text-[10px] uppercase tracking-wider text-muted-foreground"><th className="px-3 py-2">Header</th><th className="px-3 py-2">Entity</th><th className="px-3 py-2">Category</th><th className="px-3 py-2">Status</th><th className="px-3 py-2 text-right">Actions</th></tr></thead>
            <tbody>{headers.map(h => { const ent = entities.find(x => x.id === h.entity_id); return (<tr key={h.id} className="border-t border-border" data-testid={`header-row-${h.id}`}>
              <td className="px-3 py-2 font-mono font-bold">{h.header}</td>
              <td className="px-3 py-2 text-xs">{ent?.entity_name || "—"}</td>
              <td className="px-3 py-2"><Badge variant="outline" className="rounded-sm text-[10px]">{h.category}</Badge></td>
              <td className="px-3 py-2"><STATUS s={h.status} /></td>
              <td className="px-3 py-2 text-right"><Button variant="ghost" size="sm" className="rounded-sm text-red-600" onClick={() => delHeader(h.id)}><Trash2 className="h-3 w-3" /></Button></td>
            </tr>);})}{headers.length === 0 && <tr><td colSpan={5} className="text-center text-muted-foreground py-10">No headers yet.</td></tr>}</tbody></table></div></Card>
        </TabsContent>

        <TabsContent value="templates" className="space-y-3">
          <div className="flex justify-end">
            <Dialog open={openT} onOpenChange={setOpenT}>
              <DialogTrigger asChild><Button className="rounded-sm gap-2" data-testid="new-dlt-template-button"><Plus className="h-4 w-4" /> New Template</Button></DialogTrigger>
              <DialogContent className="rounded-sm max-w-xl">
                <DialogHeader><DialogTitle>Register DLT Template</DialogTitle></DialogHeader>
                <div className="space-y-3">
                  <div><Label>Header</Label>
                    <select value={tplForm.header_id} onChange={e => setTplForm({ ...tplForm, header_id: e.target.value })} className="h-9 w-full px-3 rounded-sm border border-border bg-background text-sm">
                      <option value="">Choose header…</option>{headers.map(h => <option key={h.id} value={h.id}>{h.header} ({h.category})</option>)}
                    </select>
                  </div>
                  <div className="grid grid-cols-2 gap-3">
                    <div><Label>Template ID (from operator)</Label><Input value={tplForm.template_id} onChange={e => setTplForm({ ...tplForm, template_id: e.target.value })} className="rounded-sm font-mono" data-testid="dlt-tpl-id" /></div>
                    <div><Label>Category</Label>
                      <select value={tplForm.category} onChange={e => setTplForm({ ...tplForm, category: e.target.value })} className="h-9 w-full px-3 rounded-sm border border-border bg-background text-sm">
                        <option>Transactional</option><option>Promotional</option><option>Service</option>
                      </select>
                    </div>
                  </div>
                  <div><Label>Template Name</Label><Input value={tplForm.template_name} onChange={e => setTplForm({ ...tplForm, template_name: e.target.value })} className="rounded-sm" data-testid="dlt-tpl-name" /></div>
                  <div><Label>Template Text (use {"{{var}}"} for variables)</Label><textarea value={tplForm.template_text} onChange={e => setTplForm({ ...tplForm, template_text: e.target.value })} rows={4} className="w-full font-mono text-xs p-2 rounded-sm border border-border bg-background" data-testid="dlt-tpl-text" /></div>
                </div>
                <DialogFooter><Button onClick={createTemplate} className="rounded-sm" data-testid="dlt-tpl-create-button">Create</Button></DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
          <Card className="rounded-sm shadow-none"><div className="overflow-x-auto"><table className="w-full text-sm"><thead className="bg-muted/40"><tr className="text-left text-[10px] uppercase tracking-wider text-muted-foreground"><th className="px-3 py-2">Name</th><th className="px-3 py-2">Template ID</th><th className="px-3 py-2">Category</th><th className="px-3 py-2">Preview</th><th className="px-3 py-2">Status</th><th className="px-3 py-2 text-right">Actions</th></tr></thead>
            <tbody>{templates.map(t => (<tr key={t.id} className="border-t border-border" data-testid={`tpl-row-${t.id}`}>
              <td className="px-3 py-2 font-medium">{t.template_name}</td>
              <td className="px-3 py-2 font-mono text-xs">{t.template_id}</td>
              <td className="px-3 py-2"><Badge variant="outline" className="rounded-sm text-[10px]">{t.category}</Badge></td>
              <td className="px-3 py-2 max-w-md truncate text-xs font-mono">{t.template_text}</td>
              <td className="px-3 py-2"><STATUS s={t.status} /></td>
              <td className="px-3 py-2 text-right"><Button variant="ghost" size="sm" className="rounded-sm text-red-600" onClick={() => delTemplate(t.id)}><Trash2 className="h-3 w-3" /></Button></td>
            </tr>))}{templates.length === 0 && <tr><td colSpan={6} className="text-center text-muted-foreground py-10">No templates yet.</td></tr>}</tbody></table></div></Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
