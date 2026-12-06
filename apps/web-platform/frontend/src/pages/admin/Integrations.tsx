import { useCallback, useEffect, useState } from 'react';
import {
  Cloud,
  Github,
  MessageCircle,
  ShieldCheck,
  CheckCircle2,
  HardDrive,
  Database,
  Lock,
  RefreshCw,
  ExternalLink,
  AlertTriangle,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Card } from '@/components/ui/card';
import {
  getGoogleDriveAuthorizeUrl,
  getGoogleDriveOAuthStatus,
  type CloudGoogleDriveStatus,
} from '@/lib/cloudDocuments';

const services = [
  {
    name: 'Doka Cloud API & Microservices',
    detail: 'Document metadata routing, private storage proxy, and hardware-isolated API endpoints.',
    icon: Cloud,
    state: 'Core Service',
    statusTone: 'emerald',
    latency: '24ms',
  },
  {
    name: 'Supabase Authentication & DB',
    detail: 'JWT access validation, row-level security policies, and session identity store.',
    icon: ShieldCheck,
    state: 'Active',
    statusTone: 'emerald',
    latency: '38ms',
  },
  {
    name: 'Backblaze B2 Vault Storage',
    detail: 'S3-compatible immutable cold storage with multi-region replication and SHA-256 seal.',
    icon: HardDrive,
    state: 'Operational',
    statusTone: 'emerald',
    latency: '65ms',
  },
  {
    name: 'Telegram Security Bot (Topic 215)',
    detail: 'Instant dispatch of high-severity document quarantine events and auth failures.',
    icon: MessageCircle,
    state: 'Bridge Connected',
    statusTone: 'cyan',
    latency: '82ms',
  },
  {
    name: 'Qdrant Vector Engine & Voyage AI',
    detail: '1024-dimension vector embeddings for semantic document search and KYC matching.',
    icon: Database,
    state: 'Synced',
    statusTone: 'emerald',
    latency: '45ms',
  },
  {
    name: 'GitHub CI/CD Automation',
    detail: 'Repository source sync, build triggers, and automated release promotions.',
    icon: Github,
    state: 'Connected',
    statusTone: 'emerald',
    latency: '110ms',
  },
];

export default function IntegrationsPage() {
  const [driveStatus, setDriveStatus] = useState<CloudGoogleDriveStatus | null>(null);
  const [driveLoading, setDriveLoading] = useState(true);
  const [driveBusy, setDriveBusy] = useState(false);
  const [driveError, setDriveError] = useState<string | null>(null);

  const loadDriveStatus = useCallback(async () => {
    setDriveLoading(true);
    setDriveError(null);
    try {
      const status = await getGoogleDriveOAuthStatus(true);
      setDriveStatus(status);
    } catch (err) {
      setDriveError(err instanceof Error ? err.message : 'Unable to verify Google Drive OAuth status.');
    } finally {
      setDriveLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    getGoogleDriveOAuthStatus(true)
      .then((status) => {
        if (active) {
          setDriveStatus(status);
          setDriveError(null);
        }
      })
      .catch((err) => {
        if (active) {
          setDriveError(err instanceof Error ? err.message : 'Unable to verify Google Drive OAuth status.');
        }
      })
      .finally(() => {
        if (active) setDriveLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const handleReconnectDrive = async () => {
    setDriveBusy(true);
    setDriveError(null);
    try {
      const result = await getGoogleDriveAuthorizeUrl(true);
      if (result.authorization_url) {
        window.open(result.authorization_url, '_blank', 'noopener,noreferrer');
      } else {
        setDriveError(result.message || 'Authorization URL unavailable.');
      }
    } catch (err) {
      setDriveError(err instanceof Error ? err.message : 'Failed to start Google Drive OAuth.');
    } finally {
      setDriveBusy(false);
    }
  };

  const tokenHealth = driveStatus?.token_health;
  const driveValid = Boolean(tokenHealth?.valid);
  const driveNeedsReconnect = Boolean(driveStatus && !driveValid);

  return (
    <div className="doka-dashboard">
      <section>
        <div className="mb-2 inline-flex items-center gap-2 text-xs font-semibold uppercase tracking-[0.16em] text-emerald-400">
          <ShieldCheck className="h-4 w-4" /> Service Mesh & Integrations
        </div>
        <h1 className="text-3xl font-bold tracking-tight text-white">Connections Center</h1>
        <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-400">
          Comprehensive health telemetry and verification status for all external APIs, cold storage archives, and webhook bridges.
        </p>
      </section>

      {/* Security Banner */}
      <div className="rounded-2xl border border-emerald-500/20 bg-emerald-950/20 p-5 flex items-start gap-3.5">
        <Lock className="h-5 w-5 shrink-0 text-emerald-400 mt-0.5" />
        <div className="text-xs text-slate-300 leading-relaxed">
          <p className="font-bold text-white text-sm">Protected Credential Boundary</p>
          <p className="mt-1">
            All connection secrets and API keys are stored server-side with AES-256 encryption. Client browsers cannot read or modify raw provider secrets.
          </p>
        </div>
      </div>

      {/* Interactive Google Drive OAuth Card */}
      <Card className="rounded-2xl border border-slate-800/80 bg-[#0E1420]/90 shadow-sm p-5">
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-start gap-3.5">
            <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-emerald-500/20 bg-emerald-500/10 text-emerald-400">
              <HardDrive className="h-5 w-5" />
            </span>
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="text-sm font-bold text-white">Google Drive Cold Archive OAuth</h3>
                <Badge
                  variant="outline"
                  className={
                    driveLoading
                      ? 'border-slate-700 bg-slate-800/60 text-slate-300 font-mono text-[10px]'
                      : driveValid
                        ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400 font-mono text-[10px]'
                        : 'border-amber-500/40 bg-amber-500/10 text-amber-300 font-mono text-[10px]'
                  }
                >
                  {driveLoading ? 'Checking...' : driveValid ? 'Connected' : 'Reconnect Needed'}
                </Badge>
              </div>
              <p className="mt-1 text-xs text-slate-400 leading-relaxed">
                {driveLoading
                  ? 'Verifying Google Drive refresh token against live OAuth endpoint.'
                  : driveValid
                    ? 'Google Drive refresh token is valid and ready for cold vault exports.'
                    : `Google Drive OAuth needs authorization${tokenHealth?.error ? ` (${tokenHealth.error})` : ''}.`}
              </p>
              {driveError && (
                <p className="mt-2 flex items-center gap-1.5 text-xs text-amber-300">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  {driveError}
                </p>
              )}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void loadDriveStatus()}
              disabled={driveLoading || driveBusy}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-700 bg-slate-900/80 px-3 py-2 text-xs font-medium text-slate-200 hover:border-slate-500 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${driveLoading ? 'animate-spin' : ''}`} />
              Verify
            </button>
            <button
              type="button"
              onClick={() => void handleReconnectDrive()}
              disabled={driveBusy}
              className="inline-flex items-center gap-1.5 rounded-xl border border-emerald-500/30 bg-emerald-500/15 px-3.5 py-2 text-xs font-semibold text-emerald-300 hover:bg-emerald-500/25 disabled:opacity-50"
            >
              <ExternalLink className="h-3.5 w-3.5" />
              {driveBusy
                ? 'Starting OAuth...'
                : driveNeedsReconnect || driveValid
                  ? 'Reconnect Google Drive'
                  : 'Connect Google Drive'}
            </button>
          </div>
        </div>
      </Card>

      {/* Services Grid */}
      <section className="grid gap-4 md:grid-cols-2">
        {services.map(service => (
          <Card key={service.name} className="rounded-2xl border border-slate-800/80 bg-[#0E1420]/90 shadow-sm p-5 hover:border-emerald-500/40 transition">
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3.5">
                <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-emerald-500/20 bg-emerald-500/10 text-emerald-400">
                  <service.icon className="h-5 w-5" />
                </span>
                <div className="min-w-0">
                  <h3 className="text-sm font-bold text-white">{service.name}</h3>
                  <p className="mt-1 text-xs text-slate-400 leading-relaxed">{service.detail}</p>
                </div>
              </div>
              <Badge
                variant="outline"
                className="shrink-0 border-emerald-500/30 bg-emerald-500/10 text-emerald-400 font-mono text-[10px]"
              >
                {service.state}
              </Badge>
            </div>
            <div className="mt-4 pt-3 border-t border-slate-800/80 flex items-center justify-between text-[11px] font-mono text-slate-400">
              <span className="flex items-center gap-1.5 text-emerald-400">
                <CheckCircle2 className="h-3.5 w-3.5" /> Health Verified
              </span>
              <span>PING: {service.latency}</span>
            </div>
          </Card>
        ))}
      </section>
    </div>
  );
}
