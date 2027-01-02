import { useCallback, useEffect, useState } from 'react';
import {
  Activity,
  AlertCircle,
  Cpu,
  FileText,
  Key,
  RefreshCw,
  ShieldCheck,
  TrendingUp,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { dokaApiFetch } from '@/lib/apiClient';

interface ProviderStatus {
  configured: boolean;
  enabled: boolean;
  status: string;
  model: string;
  env_var: string;
  purpose: string;
  calls_today: number;
  errors_today: number;
  last_used?: string | null;
  last_error?: string | null;
}

interface WorkerAiUsage {
  project: string;
  edition: string;
  timestamp: string;
  date: string;
  total_calls_today: number;
  total_errors_today: number;
  active_chain: string[];
  providers: Record<string, ProviderStatus>;
}

interface AdminStats {
  documents: {
    total: number;
    pending_review: number;
    approved_today: number;
    rejected_today: number;
    category_distribution: Record<string, number>;
    status_distribution: Record<string, number>;
  };
}

interface AuditEvent {
  id: string;
  action: string;
  filename?: string | null;
  document_id?: string | null;
  created_at: string;
  metadata?: Record<string, unknown>;
}

export default function AiUsage() {
  const [usage, setUsage] = useState<WorkerAiUsage | null>(null);
  const [stats, setStats] = useState<AdminStats | null>(null);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const loadTelemetry = useCallback(async () => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const [uRes, sRes, aRes] = await Promise.all([
        dokaApiFetch('/api/ai/usage'),
        dokaApiFetch('/api/admin/stats'),
        dokaApiFetch('/api/audit?limit=15'),
      ]);
      if (!uRes.ok) {
        const errPayload = await uRes.json().catch(() => ({}));
        throw new Error(errPayload?.detail || `AI telemetry returned HTTP ${uRes.status}`);
      }
      const uData = (await uRes.json()) as WorkerAiUsage;
      setUsage(uData);

      if (sRes.ok) {
        setStats((await sRes.json()) as AdminStats);
      }
      if (aRes.ok) {
        const aData = await aRes.json();
        setEvents(Array.isArray(aData?.events) ? aData.events : []);
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Failed to load live AI telemetry.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadTelemetry();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [loadTelemetry]);

  const providerEntries = Object.entries(usage?.providers || {});
  const categoryEntries = Object.entries(stats?.documents?.category_distribution || {});
  const totalDocs = stats?.documents?.total ?? 0;

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 rounded-2xl border border-slate-800 bg-[#0d131f] p-5 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-blue-500/15 text-blue-400">
            <Cpu className="h-6 w-6" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-white">
              Free-Tier AI Telemetry &amp; Document Health
            </h1>
            <p className="mt-0.5 text-xs text-slate-400">
              Live status from Cloudflare Worker ({usage?.edition || 'cloud-api'}) — Gemini, OpenRouter `:free`, Cloudflare Workers AI &amp; Supabase
            </p>
          </div>
        </div>

        <Button
          variant="outline"
          size="sm"
          onClick={() => void loadTelemetry()}
          disabled={loading}
          className="h-9 self-start rounded-xl border-slate-700 bg-slate-800/80 text-xs text-slate-300 hover:bg-slate-700 hover:text-white sm:self-auto"
        >
          <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          Refresh Live Metrics
        </Button>
      </div>

      {errorMsg && (
        <div className="flex items-center gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-xs text-rose-300" role="alert">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          <span>{errorMsg}</span>
        </div>
      )}

      <div className="grid gap-4 sm:grid-cols-3">
        <Card className="rounded-2xl border border-slate-800 bg-[#0d131f]">
          <CardContent className="p-5">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-400">Cloud Documents</span>
              <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-blue-500/10 text-blue-400">
                <FileText className="h-4 w-4" />
              </span>
            </div>
            <div className="mt-4 flex items-baseline gap-2">
              <span className="text-3xl font-extrabold tracking-tight text-white">{loading ? '…' : totalDocs}</span>
              <span className="text-xs font-semibold text-emerald-400">Supabase Vault</span>
            </div>
            <p className="mt-2 text-xs text-slate-400">
              {stats ? `${stats.documents.approved_today} active · ${stats.documents.pending_review} in review` : 'Authenticated document count'}
            </p>
          </CardContent>
        </Card>

        <Card className="rounded-2xl border border-slate-800 bg-[#0d131f]">
          <CardContent className="p-5">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-400">Active Free AI Chain</span>
              <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-emerald-500/10 text-emerald-400">
                <TrendingUp className="h-4 w-4" />
              </span>
            </div>
            <div className="mt-4 flex items-baseline gap-2">
              <span className="text-3xl font-extrabold tracking-tight text-white">
                {usage ? usage.active_chain.length : '…'}
              </span>
              <span className="text-xs font-semibold text-cyan-400">Zero Billing Plan</span>
            </div>
            <p className="mt-2 text-xs text-slate-400 truncate">
              {usage?.active_chain?.length ? usage.active_chain.join(' → ') : 'Checking Worker secrets…'}
            </p>
          </CardContent>
        </Card>

        <Card className="rounded-2xl border border-slate-800 bg-[#0d131f]">
          <CardContent className="p-5">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-400">Worker AI Calls / Errors</span>
              <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-purple-500/10 text-purple-400">
                <ShieldCheck className="h-4 w-4" />
              </span>
            </div>
            <div className="mt-4 flex items-baseline gap-2">
              <span className="text-3xl font-extrabold tracking-tight text-white">
                {usage ? `${usage.total_calls_today} / ${usage.total_errors_today}` : '…'}
              </span>
              <span className="text-xs text-slate-400">today</span>
            </div>
            <p className="mt-2 text-xs text-slate-400">Per-isolate Worker counters ({usage?.date || 'UTC'})</p>
          </CardContent>
        </Card>
      </div>

      <div className="rounded-2xl border border-slate-800 bg-[#0d131f] p-5">
        <div className="flex items-center justify-between border-b border-slate-800 pb-4">
          <div className="flex items-center gap-2">
            <Key className="h-4 w-4 text-blue-400" />
            <h2 className="text-sm font-bold text-white">Configured Free-Tier Provider Registry</h2>
          </div>
          <span className="text-xs text-slate-400">Secrets stored in Cloudflare Worker only</span>
        </div>

        <div className="mt-4 grid gap-3 md:grid-cols-2">
          {providerEntries.map(([name, info]) => (
            <div key={name} className="rounded-xl border border-slate-800/80 bg-[#121a28] p-4 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-mono font-bold text-cyan-300 uppercase">{name} ({info.env_var})</span>
                <Badge
                  variant="outline"
                  className={`text-[10px] font-semibold ${
                    info.status === 'active'
                      ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400'
                      : info.status === 'degraded'
                        ? 'border-amber-500/30 bg-amber-500/10 text-amber-400'
                        : 'border-slate-700 bg-slate-800 text-slate-400'
                  }`}
                >
                  {info.status.toUpperCase()}
                </Badge>
              </div>
              <p className="text-xs text-slate-300">{info.purpose}</p>
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-slate-400">
                <span className="truncate max-w-[320px]">model: {info.model}</span>
                <span>calls={info.calls_today} err={info.errors_today}</span>
              </div>
              {info.last_error && (
                <div className="text-[11px] text-amber-300">Last error: {info.last_error}</div>
              )}
            </div>
          ))}
        </div>
      </div>

      {categoryEntries.length > 0 && (
        <div className="rounded-2xl border border-slate-800 bg-[#0d131f] p-5 space-y-3">
          <h3 className="text-xs font-bold uppercase tracking-wider text-slate-200">Live Document Category Distribution</h3>
          <div className="space-y-2">
            {categoryEntries.map(([cat, count]) => {
              const pct = totalDocs > 0 ? Math.round((count / totalDocs) * 100) : 0;
              return (
                <div key={cat} className="space-y-1">
                  <div className="flex justify-between text-xs">
                    <span className="text-slate-300">{cat}</span>
                    <span className="font-mono text-slate-400">{count} ({pct}%)</span>
                  </div>
                  <div className="h-2 w-full rounded-full bg-slate-800 overflow-hidden">
                    <div className="h-full rounded-full bg-cyan-500" style={{ width: `${pct}%` }} />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      <div className="rounded-2xl border border-slate-800 bg-[#0d131f] p-5">
        <div className="flex items-center justify-between border-b border-slate-800 pb-4">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-emerald-400" />
            <h2 className="text-sm font-bold text-white">Recent Supabase Vault Audit Events</h2>
          </div>
          <span className="text-xs text-slate-400">Live Worker Audit Feed</span>
        </div>

        <div className="mt-4 overflow-x-auto">
          {events.length === 0 ? (
            <p className="py-4 text-xs text-slate-400">No recent audit events recorded yet.</p>
          ) : (
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-800/80 text-[11px] text-slate-400 font-semibold uppercase tracking-wider">
                  <th className="pb-3 pl-2">Timestamp</th>
                  <th className="pb-3">Action</th>
                  <th className="pb-3">Document</th>
                  <th className="pb-3 pr-2 text-right">Details</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono">
                {events.map((evt) => (
                  <tr key={evt.id} className="hover:bg-slate-800/30 transition-colors">
                    <td className="py-3 pl-2 text-slate-500">{new Date(evt.created_at).toLocaleString()}</td>
                    <td className="py-3 text-cyan-300">{evt.action}</td>
                    <td className="py-3 font-sans text-slate-200">{evt.filename || evt.document_id || 'Workspace'}</td>
                    <td className="py-3 pr-2 text-right text-slate-400 truncate max-w-[260px]">
                      {evt.metadata ? JSON.stringify(evt.metadata) : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
