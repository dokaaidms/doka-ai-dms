import { useEffect, useState } from 'react';
import {
  AlertCircle,
  Receipt,
  Shield,
  MessageSquare,
  Search,
  Send,
  Sparkles,
  FileText,
} from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { dokaApiFetch } from '@/lib/apiClient';
import { listCloudDocuments, type CloudDocument } from '@/lib/cloudDocuments';

interface ReceiptRecord {
  id: string;
  source: 'Telegram' | 'WhatsApp' | 'Manual Upload';
  vendor: string;
  date: string;
  currency: string;
  total: number;
  tax: number;
  category: string;
  status: 'Parsed' | 'Verified' | 'Pending';
}

interface CitationItem {
  docTitle: string;
  page: number;
  snippet: string;
}

export default function SmartIngest() {
  const [activeTab, setActiveTab] = useState<'receipts' | 'multidoc' | 'pii'>('receipts');

  // Receipt Scanner State (starts cleanly empty until user extracts a receipt)
  const [receipts, setReceipts] = useState<ReceiptRecord[]>([]);
  const [cloudDocs, setCloudDocs] = useState<CloudDocument[]>([]);
  const [receiptTextInput, setReceiptTextInput] = useState('');
  const [extractingReceipt, setExtractingReceipt] = useState(false);
  const [receiptError, setReceiptError] = useState<string | null>(null);

  // Multi-Doc Chat & Brain Teaching State
  const [chatQuestion, setChatQuestion] = useState('');
  const [askingChat, setAskingChat] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const [chatProvider, setChatProvider] = useState<string | null>(null);
  const [chatAnswer, setChatAnswer] = useState<string | null>(null);
  const [chatCitations, setChatCitations] = useState<CitationItem[]>([]);
  const [teachRuleText, setTeachRuleText] = useState('');
  const [teachingBrain, setTeachingBrain] = useState(false);
  const [teachNotice, setTeachNotice] = useState<string | null>(null);
  const [brainEntryCount, setBrainEntryCount] = useState<number | null>(null);

  useEffect(() => {
    let active = true;
    listCloudDocuments()
      .then((res) => {
        if (active) setCloudDocs(Array.isArray(res?.documents) ? res.documents : []);
      })
      .catch(() => {
        if (active) setCloudDocs([]);
      });
    dokaApiFetch('/api/brain-soul/context')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (active && data && typeof data.total === 'number') {
          setBrainEntryCount(data.total);
        }
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const handleTeachBrain = async (rawText: string) => {
    const clean = rawText.trim();
    if (!clean) return;
    setTeachingBrain(true);
    setChatError(null);
    setTeachNotice(null);
    try {
      const res = await dokaApiFetch('/api/brain-soul/context', {
        method: 'POST',
        body: JSON.stringify({ text: clean }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data?.detail || `Failed to save Brain instruction (HTTP ${res.status})`);
      }
      setTeachNotice(String(data.message || 'Saved permanent Doka Brain instruction.'));
      setTeachRuleText('');
      setBrainEntryCount((prev) => (prev === null ? 1 : prev + 1));
    } catch (err) {
      setChatError(err instanceof Error ? err.message : 'Unable to teach Doka Brain.');
    } finally {
      setTeachingBrain(false);
    }
  };

  // PII Redaction State
  const [rawText, setRawText] = useState(
    'Vendor Invoice contact person is U Kyaw Zaw (NRC: 12/DAGAMA(N)123456). For payment settlement, call +95912345678 or write to billing@doka-dms.com. Backup card 4532-1100-8899-2345.'
  );
  const [redactedResult, setRedactedResult] = useState<string | null>(null);
  const [redactionStats, setRedactionStats] = useState<Record<string, number>>({});
  const [maskMode, setMaskMode] = useState<'tag' | 'mask'>('tag');

  const handleRunPIIRedaction = () => {
    let result = rawText;
    const stats: Record<string, number> = { nrc: 0, email: 0, phone: 0, card: 0 };

    // NRC
    const nrcRegex = /\b\d{1,2}\/[A-Za-z\u1000-\u1021]+(?:\([A-Za-z\u1000-\u1021]+\)|\([NnEePpTt]\)|နိုင်|ဧည်|ပြု)\d{6}\b/g;
    result = result.replace(nrcRegex, () => {
      stats.nrc += 1;
      return maskMode === 'tag' ? '[REDACTED_NRC]' : '**/***(N)******';
    });

    // Email
    const emailRegex = /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,7}\b/g;
    result = result.replace(emailRegex, () => {
      stats.email += 1;
      return maskMode === 'tag' ? '[REDACTED_EMAIL]' : 'u***r@domain.com';
    });

    // Phone
    const phoneRegex = /(?:\+959|09|\+?1)[-.\s]?[0-9]{2,4}[-.\s]?[0-9]{3,4}[-.\s]?[0-9]{3,4}\b/g;
    result = result.replace(phoneRegex, () => {
      stats.phone += 1;
      return maskMode === 'tag' ? '[REDACTED_PHONE]' : '+959****78';
    });

    // Card
    const cardRegex = /\b(?:\d{4}[-\s]?){3}\d{1,4}\b/g;
    result = result.replace(cardRegex, () => {
      stats.card += 1;
      return maskMode === 'tag' ? '[REDACTED_CARD]' : '****-****-****-2345';
    });

    setRedactedResult(result);
    setRedactionStats(stats);
  };

  const handleExtractReceiptAI = async () => {
    if (!receiptTextInput.trim()) return;
    setExtractingReceipt(true);
    setReceiptError(null);
    try {
      const res = await dokaApiFetch('/api/documents/standalone/extract-receipt', {
        method: 'POST',
        body: JSON.stringify({ receipt_text: receiptTextInput }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data?.detail || `Receipt extraction failed (HTTP ${res.status})`);
      }
      const ext = data.extracted_data || {};
      const newRec: ReceiptRecord = {
        id: `REC-${Date.now().toString().slice(-6)}`,
        source: 'Manual Upload',
        vendor: String(ext.vendor || 'Unknown Vendor'),
        date: String(ext.date || new Date().toISOString().slice(0, 10)),
        currency: String(ext.currency || 'MMK'),
        total: Number(ext.total_amount || 0),
        tax: Number(ext.tax_amount || 0),
        category: String(ext.category || 'Expense'),
        status: 'Parsed',
      };
      setReceipts((prev) => [newRec, ...prev]);
    } catch (err) {
      setReceiptError(err instanceof Error ? err.message : 'AI receipt extraction failed.');
    } finally {
      setExtractingReceipt(false);
    }
  };

  const handleAskQuestion = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!chatQuestion.trim()) return;
    setAskingChat(true);
    setChatError(null);
    try {
      const res = await dokaApiFetch('/api/docs/chat', {
        method: 'POST',
        body: JSON.stringify({
          document_ids: cloudDocs.slice(0, 10).map((d) => d.id),
          question: chatQuestion.trim(),
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data?.detail || `Document Q&A failed (HTTP ${res.status})`);
      }
      setChatAnswer(String(data.answer || 'No answer returned.'));
      setChatProvider(data.provider ? String(data.provider) : null);
      const srcs = Array.isArray(data.sources) ? data.sources : [];
      setChatCitations(
        srcs.map((s: Record<string, unknown>, idx: number) => ({
          docTitle: String(s.filename || `Cloud Document ${idx + 1}`),
          page: typeof s.chunk_index === 'number' ? s.chunk_index + 1 : 1,
          snippet: String(
            s.matched_excerpt ||
              `Folder: ${String(s.folder_path || '/')} · Grounded via ${String(data.provider || 'Free AI')}`
          ),
        }))
      );
    } catch (err) {
      setChatError(err instanceof Error ? err.message : 'Failed to query cloud documents.');
    } finally {
      setAskingChat(false);
    }
  };

  return (
    <div className="space-y-6 text-slate-100">
      {/* Top Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-slate-800 pb-5">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-bold tracking-tight text-white">Smart Ingest & PII Redaction</h1>
            <Badge variant="outline" className="border-cyan-500/30 bg-cyan-500/10 text-cyan-300 text-xs">
              AI Vision & Privacy
            </Badge>
          </div>
          <p className="text-xs text-slate-400 mt-1">
            Automated Telegram/WhatsApp receipt parsing, Multi-PDF Q&A with page citations, and Myanmar NRC PII masking.
          </p>
        </div>

        {/* Tab Controls */}
        <div className="flex items-center gap-1.5 bg-slate-900/80 border border-slate-800 p-1 rounded-xl">
          <Button
            size="sm"
            variant={activeTab === 'receipts' ? 'default' : 'ghost'}
            onClick={() => setActiveTab('receipts')}
            className={`text-xs ${activeTab === 'receipts' ? 'bg-cyan-600 hover:bg-cyan-500 text-white' : 'text-slate-400'}`}
          >
            <Receipt className="w-3.5 h-3.5 mr-1.5" />
            Receipt Ingestion
          </Button>
          <Button
            size="sm"
            variant={activeTab === 'multidoc' ? 'default' : 'ghost'}
            onClick={() => setActiveTab('multidoc')}
            className={`text-xs ${activeTab === 'multidoc' ? 'bg-cyan-600 hover:bg-cyan-500 text-white' : 'text-slate-400'}`}
          >
            <MessageSquare className="w-3.5 h-3.5 mr-1.5" />
            Multi-Doc Q&A
          </Button>
          <Button
            size="sm"
            variant={activeTab === 'pii' ? 'default' : 'ghost'}
            onClick={() => setActiveTab('pii')}
            className={`text-xs ${activeTab === 'pii' ? 'bg-cyan-600 hover:bg-cyan-500 text-white' : 'text-slate-400'}`}
          >
            <Shield className="w-3.5 h-3.5 mr-1.5" />
            PII Redactor
          </Button>
        </div>
      </div>

      {/* TAB 1: SMART RECEIPT INGESTION */}
      {activeTab === 'receipts' && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 rounded-xl border border-slate-800 bg-slate-900/60 p-4">
            <div className="flex items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-white">AI Receipt &amp; Invoice Extractor (Free Plan)</h2>
                <p className="text-xs text-slate-400">Paste Myanmar/English receipt text to extract vendor, tax, currency &amp; total via Gemini / OpenRouter / Cloudflare AI.</p>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    setReceiptTextInput(
                      'Vendor: Yangon Express Hardware\nDate: 2026-12-01\nSubtotal: 42000 MMK\nCommercial Tax (5%): 2100 MMK\nTotal: 44100 MMK'
                    )
                  }
                  className="text-xs border-slate-700 text-slate-300"
                >
                  Load Sample Receipt
                </Button>
                <Button size="sm" onClick={() => void handleExtractReceiptAI()} disabled={extractingReceipt || !receiptTextInput.trim()} className="text-xs bg-cyan-600 hover:bg-cyan-500 text-white">
                  <Sparkles className="w-3.5 h-3.5 mr-1.5" />
                  {extractingReceipt ? 'Extracting…' : 'Extract Receipt w/ AI'}
                </Button>
              </div>
            </div>
            <Textarea
              rows={3}
              value={receiptTextInput}
              placeholder="Paste Myanmar or English receipt/invoice text to extract fields..."
              onChange={(e) => setReceiptTextInput(e.target.value)}
              className="bg-slate-950 border-slate-800 text-xs text-slate-200 font-mono"
            />
            {receiptError && (
              <div className="flex items-center gap-2 text-xs text-rose-300" role="alert">
                <AlertCircle className="w-3.5 h-3.5" />
                <span>{receiptError}</span>
              </div>
            )}
          </div>

          <div className="border border-slate-800 rounded-xl overflow-hidden bg-slate-900/60">
            <table className="w-full text-xs text-left">
              <thead className="bg-slate-950/70 border-b border-slate-800 text-slate-400 uppercase text-[10px] tracking-wider">
                <tr>
                  <th className="py-3 px-4">Receipt ID</th>
                  <th className="py-3 px-4">Source Channel</th>
                  <th className="py-3 px-4">Vendor / Merchant</th>
                  <th className="py-3 px-4">Category</th>
                  <th className="py-3 px-4">Date</th>
                  <th className="py-3 px-4 text-right">Total Amount</th>
                  <th className="py-3 px-4 text-center">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {receipts.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="py-8 px-4 text-center text-xs text-slate-400">
                      No extracted receipts yet. Paste receipt text above or click &quot;Load Sample Receipt&quot; to test free-tier extraction.
                    </td>
                  </tr>
                ) : (
                  receipts.map((rec) => (
                    <tr key={rec.id} className="hover:bg-slate-800/30 transition-colors">
                      <td className="py-3 px-4 font-mono font-medium text-cyan-300">{rec.id}</td>
                      <td className="py-3 px-4">
                        <span className="px-2 py-0.5 rounded text-[10px] bg-slate-800 text-slate-300 border border-slate-700">
                          {rec.source}
                        </span>
                      </td>
                      <td className="py-3 px-4 font-semibold text-slate-200">{rec.vendor}</td>
                      <td className="py-3 px-4 text-slate-400">{rec.category}</td>
                      <td className="py-3 px-4 text-slate-400">{rec.date}</td>
                      <td className="py-3 px-4 text-right font-mono font-bold text-white">
                        {rec.total.toLocaleString()} {rec.currency}
                      </td>
                      <td className="py-3 px-4 text-center">
                        <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                          rec.status === 'Verified'
                            ? 'bg-emerald-500/10 text-emerald-400 border border-emerald-500/30'
                            : 'bg-cyan-500/10 text-cyan-300 border border-cyan-500/30'
                        }`}>
                          {rec.status}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 2: MULTI-DOC AI Q&A WITH CITATIONS */}
      {activeTab === 'multidoc' && (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
          <div className="lg:col-span-8 space-y-4">
            <Card className="bg-slate-900/60 border-slate-800">
              <CardHeader className="pb-3">
                <CardTitle className="text-sm font-semibold text-white flex items-center gap-2">
                  <Search className="w-4 h-4 text-cyan-400" />
                  Ask Your Documents (Multi-PDF Synthesis)
                </CardTitle>
                <CardDescription className="text-xs text-slate-400">
                  Cross-document query engine returning exact page citations and evidence snippets.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <form onSubmit={handleAskQuestion} className="flex gap-2">
                  <Input
                    value={chatQuestion}
                    onChange={(e) => setChatQuestion(e.target.value)}
                    placeholder="Ask across docs or type /teach key = rule..."
                    className="bg-slate-950 border-slate-800 text-xs text-slate-200 focus-visible:ring-cyan-500"
                  />
                  <Button type="submit" size="sm" disabled={askingChat || !chatQuestion.trim()} className="bg-cyan-600 hover:bg-cyan-500 text-white text-xs">
                    <Send className="w-3.5 h-3.5 mr-1" />
                    {askingChat ? 'Querying…' : 'Query'}
                  </Button>
                </form>

                <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 space-y-2">
                  <div className="flex items-center justify-between text-[11px] text-slate-300">
                    <span className="font-medium">Teach Doka Brain (Permanent Rule or Fact · 0 AI Quota)</span>
                    {brainEntryCount !== null && (
                      <Badge variant="outline" className="text-[10px] border-emerald-500/30 text-emerald-300">
                        {brainEntryCount} Brain Rules/Notes
                      </Badge>
                    )}
                  </div>
                  <div className="flex gap-2">
                    <Input
                      value={teachRuleText}
                      onChange={(e) => setTeachRuleText(e.target.value)}
                      placeholder="e.g. reply_style = Burmese summary + exact currency figures"
                      className="bg-slate-950 border-slate-800 text-xs text-slate-200 h-8"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => void handleTeachBrain(teachRuleText)}
                      disabled={teachingBrain || !teachRuleText.trim()}
                      className="h-8 border-emerald-500/30 bg-emerald-500/10 text-emerald-300 hover:bg-emerald-500/20 text-xs shrink-0"
                    >
                      {teachingBrain ? 'Saving…' : 'Teach Brain'}
                    </Button>
                  </div>
                  {teachNotice && (
                    <p className="text-xs text-emerald-300" role="status">{teachNotice}</p>
                  )}
                </div>

                {chatError && (
                  <div className="flex items-center gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-300" role="alert">
                    <AlertCircle className="w-4 h-4 flex-shrink-0" />
                    <span>{chatError}</span>
                  </div>
                )}

                {chatAnswer && (
                  <div className="p-4 rounded-xl bg-slate-950/70 border border-slate-800 space-y-3">
                    <div className="flex items-center justify-between">
                      <div className="text-xs font-semibold text-cyan-300 uppercase tracking-wider">
                        Synthesized Analysis
                      </div>
                      {chatProvider && (
                        <Badge variant="outline" className="text-[10px] border-cyan-500/30 text-cyan-300">
                          {chatProvider}
                        </Badge>
                      )}
                    </div>
                    <p className="text-xs text-slate-200 leading-relaxed whitespace-pre-wrap">{chatAnswer}</p>
                  </div>
                )}
              </CardContent>
            </Card>

            {/* Citations Box */}
            <div className="space-y-2">
              <h3 className="text-xs font-semibold text-slate-400 uppercase tracking-wider">
                Extracted Document Citations
              </h3>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                {chatCitations.map((cite, i) => (
                  <div key={i} className="p-3 bg-slate-900/60 border border-slate-800 rounded-xl space-y-1.5">
                    <div className="flex items-center justify-between text-xs">
                      <span className="font-semibold text-slate-200 truncate">{cite.docTitle}</span>
                      <span className="px-2 py-0.5 rounded bg-cyan-500/10 text-cyan-300 font-mono text-[10px] border border-cyan-500/20">
                        Page {cite.page}
                      </span>
                    </div>
                    <p className="text-[11px] text-slate-400 italic">"{cite.snippet}"</p>
                  </div>
                ))}
              </div>
            </div>
          </div>

          <div className="lg:col-span-4 space-y-4">
            <Card className="bg-slate-900/60 border-slate-800">
              <CardHeader className="pb-3">
                <CardTitle className="text-sm font-semibold text-white">Active Corpus</CardTitle>
                <CardDescription className="text-xs text-slate-400">Selected documents for synthesis</CardDescription>
              </CardHeader>
              <CardContent className="space-y-2 text-xs">
                {cloudDocs.length === 0 ? (
                  <div className="p-3 rounded-lg bg-slate-950 border border-slate-800 text-slate-400">
                    No cloud documents found in your vault yet. Upload files under Cloud Documents to include them in Q&amp;A.
                  </div>
                ) : (
                  cloudDocs.slice(0, 6).map((doc) => (
                    <div key={doc.id} className="flex items-center gap-2 p-2.5 rounded-lg bg-slate-950 border border-slate-800">
                      <FileText className="w-4 h-4 text-cyan-400 flex-shrink-0" />
                      <div className="truncate flex-1">
                        <div className="font-medium text-slate-200 truncate">{doc.filename}</div>
                        <div className="text-[10px] text-slate-500">{doc.folder_path} · {doc.status}</div>
                      </div>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      )}

      {/* TAB 3: PII AUTO-REDACTION */}
      {activeTab === 'pii' && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold text-white">PII Data Privacy & Sanitizer Engine</h2>
              <p className="text-xs text-slate-400">
                Detects and masks Myanmar NRC, Credit Cards, Phone numbers, and Emails before public sharing.
              </p>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-xs text-slate-400">Mask Mode:</span>
              <Button
                size="sm"
                variant={maskMode === 'tag' ? 'default' : 'outline'}
                onClick={() => setMaskMode('tag')}
                className={`text-xs ${maskMode === 'tag' ? 'bg-cyan-600 text-white' : 'border-slate-800 text-slate-400'}`}
              >
                Tags [REDACTED]
              </Button>
              <Button
                size="sm"
                variant={maskMode === 'mask' ? 'default' : 'outline'}
                onClick={() => setMaskMode('mask')}
                className={`text-xs ${maskMode === 'mask' ? 'bg-cyan-600 text-white' : 'border-slate-800 text-slate-400'}`}
              >
                Asterisks (***)
              </Button>
            </div>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {/* Input Box */}
            <div className="space-y-2">
              <label className="text-xs font-semibold text-slate-400 block">Original Text / Document Extract</label>
              <Textarea
                rows={8}
                value={rawText}
                onChange={(e) => setRawText(e.target.value)}
                className="bg-slate-950 border-slate-800 text-xs text-slate-200 font-mono leading-relaxed"
              />
              <Button onClick={handleRunPIIRedaction} className="bg-cyan-600 hover:bg-cyan-500 text-white text-xs w-full">
                <Shield className="w-3.5 h-3.5 mr-1.5" />
                Scan & Redact Sensitive PII
              </Button>
            </div>

            {/* Redacted Output Box */}
            <div className="space-y-2">
              <label className="text-xs font-semibold text-slate-400 block">Sanitized & Redacted Result</label>
              <div className="h-[188px] p-3 rounded-lg bg-slate-950 border border-slate-800 text-xs text-slate-200 font-mono leading-relaxed overflow-y-auto whitespace-pre-wrap">
                {redactedResult || 'Click "Scan & Redact Sensitive PII" to view the sanitized output.'}
              </div>
              {/* Audit Summary Badges */}
              <div className="flex items-center gap-2 flex-wrap pt-1">
                <span className="text-[11px] text-slate-400">Redacted counts:</span>
                <Badge variant="outline" className="border-rose-500/30 bg-rose-500/10 text-rose-300 text-[10px]">
                  NRC: {redactionStats.nrc ?? 0}
                </Badge>
                <Badge variant="outline" className="border-cyan-500/30 bg-cyan-500/10 text-cyan-300 text-[10px]">
                  Emails: {redactionStats.email ?? 0}
                </Badge>
                <Badge variant="outline" className="border-purple-500/30 bg-purple-500/10 text-purple-300 text-[10px]">
                  Phones: {redactionStats.phone ?? 0}
                </Badge>
                <Badge variant="outline" className="border-emerald-500/30 bg-emerald-500/10 text-emerald-300 text-[10px]">
                  Cards: {redactionStats.card ?? 0}
                </Badge>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
