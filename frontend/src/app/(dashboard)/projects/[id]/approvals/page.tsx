"use client";

import { useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { CheckCircle, XCircle, FileText, FileCheck } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useAuthStore, useProjectStore } from "@/stores";
import { getNoteVersions, type Note, type ProjectMember, type StoredFile, type Template } from "@/lib/api";
import { formatFileSize, getErrorMessage } from "@/lib/utils";
import { statusText } from "@/components/constants";
import { useActionFeedback } from "@/hooks/use-action-feedback";
import { ApprovalsListSkeleton } from "@/components/skeletons";
import { FileDownloadButton } from "@/components/file-download-button";

/** 卡片内预览最多展示字数，超出折叠。 */
const PREVIEW_LIMIT = 300;

function formatTime(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("zh-CN");
}

interface ApprovalCardProps {
  token: string;
  note: Note;
  members: ProjectMember[];
  templates: Template[];
  comment: string;
  submitting: boolean;
  onCommentChange: (value: string) => void;
  onAction: (noteId: number, action: "approve" | "return") => void;
}

interface FileApprovalCardProps {
  file: StoredFile;
  comment: string;
  submitting: boolean;
  onCommentChange: (value: string) => void;
  onAction: (fileId: number, action: "approve" | "reject") => void;
}

function FileApprovalCard({ file, comment, submitting, onCommentChange, onAction }: FileApprovalCardProps) {
  return (
    <Card data-testid={`approval-file-${file.id}`} className="border-border/75 shadow-card hover:border-primary/40 transition-all">
      <CardHeader className="pb-3">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0 flex-1 space-y-1">
            <CardTitle className="text-base flex items-center gap-2 font-semibold">
              <FileCheck className="h-4 w-4 shrink-0 text-primary" />
              <div className="min-w-0 flex-1">
                <FileDownloadButton file={file} />
              </div>
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              知识文档 · {file.mime_type || "未知格式"} · {formatFileSize(file.file_size)}
            </p>
          </div>
          <Badge variant="secondary" className="shrink-0">待审核资料</Badge>
        </div>
      </CardHeader>
      <CardContent>
        <div className="space-y-3">
          <Textarea
            placeholder="填写审核意见（可选）"
            value={comment}
            disabled={submitting}
            onChange={(event) => onCommentChange(event.target.value)}
            rows={2}
            className="text-xs"
          />
          <div className="flex gap-2">
            <Button size="sm" variant="success" disabled={submitting} isLoading={submitting} onClick={() => onAction(file.id, "approve")} className="shadow-subtle">
              <CheckCircle className="mr-1 h-3.5 w-3.5" />通过
            </Button>
            <Button size="sm" variant="destructive" disabled={submitting} onClick={() => onAction(file.id, "reject")} className="shadow-subtle">
              <XCircle className="mr-1 h-3.5 w-3.5" />拒绝
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

function ApprovalCard({ token, note, members, templates, comment, submitting, onCommentChange, onAction }: ApprovalCardProps) {
  const [previewText, setPreviewText] = useState("");
  const [fixedFields, setFixedFields] = useState<Record<string, string>>({});
  const [submittedAt, setSubmittedAt] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(true);
  const [previewError, setPreviewError] = useState("");

  // 拉取最新版内容用于审批前预览；失败静默降级，不阻塞审批操作。
  useEffect(() => {
    let cancelled = false;
    getNoteVersions(token, note.id)
      .then((versions) => {
        if (cancelled) return;
        const latest = versions[0];
        if (!latest) {
          setPreviewError("未找到笔记版本，请刷新后重试");
          setPreviewLoading(false);
          return;
        }
        const text = (latest.content_json?.text as string)
          || (latest.content_json?.content as string)
          || "";
        setPreviewText(text);
        setFixedFields(latest.fixed_fields_json && typeof latest.fixed_fields_json === "object" ? latest.fixed_fields_json : {});
        setSubmittedAt(latest.created_at);
        setPreviewError("");
        setPreviewLoading(false);
      })
      .catch((cause) => {
        if (cancelled) return;
        setPreviewError(getErrorMessage(cause, "笔记内容加载失败，请刷新后重试"));
        setPreviewLoading(false);
      });
    return () => { cancelled = true; };
  }, [token, note.id]);

  const submitter = members.find((m) => m.user_id === note.owner_user_id);
  const matchedTemplate = note.template_id != null
    ? templates.find((item) => item.id === note.template_id)
    : undefined;
  const structuredFields: Array<{ key: string; label: string; value: string }> = [];
  const seenKeys = new Set<string>();
  for (const field of matchedTemplate?.schema_json.fields ?? []) {
    const raw = fixedFields[field.key];
    const value = typeof raw === "string" ? raw.trim() : raw != null ? String(raw).trim() : "";
    if (value) structuredFields.push({ key: field.key, label: field.label || field.key, value });
    seenKeys.add(field.key);
  }
  for (const [key, raw] of Object.entries(fixedFields)) {
    if (seenKeys.has(key)) continue;
    const value = typeof raw === "string" ? raw.trim() : raw != null ? String(raw).trim() : "";
    if (value) structuredFields.push({ key, label: key, value });
  }
  const needCollapse = previewText.length > PREVIEW_LIMIT;
  const shownText = expanded || !needCollapse ? previewText : `${previewText.slice(0, PREVIEW_LIMIT)}…`;

  return (
    <Card data-testid={`approval-note-${note.id}`} className="border-border/75 shadow-card hover:border-primary/40 transition-all">
      <CardHeader className="pb-3">
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <CardTitle className="text-base flex items-center gap-2 font-semibold">
              <FileText className="h-4 w-4 text-primary" />
              {note.title}
            </CardTitle>
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <Badge variant="outline" className="text-[10px] py-0 h-4">{note.experiment_type}</Badge>
              <span>{note.experiment_date || "—"}</span>
              <span>·</span>
              <span>提交人：{submitter?.display_name || (submitter ? `用户 #${note.owner_user_id}` : `#${note.owner_user_id}`)}</span>
              <span>·</span>
              <span>提交时间：{formatTime(submittedAt || note.updated_at)}</span>
            </div>
          </div>
          <Badge variant="secondary" className="shrink-0">{statusText[note.status] || note.status}</Badge>
        </div>
      </CardHeader>
      <CardContent>
        <div className="space-y-3">
          {previewLoading && <p className="text-xs text-muted-foreground">正在加载笔记内容...</p>}
          {previewError && <p className="rounded-lg bg-destructive/10 p-2.5 text-xs text-destructive">{previewError}</p>}
          {structuredFields.length > 0 && (
            <dl className="grid gap-2 rounded-lg border border-border/60 bg-muted/25 p-3 text-xs sm:grid-cols-2">
              {structuredFields.map((item) => (
                <div key={item.key} className="space-y-0.5">
                  <dt className="font-medium text-muted-foreground">{item.label}</dt>
                  <dd className="whitespace-pre-wrap break-words text-foreground">{item.value}</dd>
                </div>
              ))}
            </dl>
          )}
          {previewText && (
            <div className="rounded-lg border border-border/60 bg-muted/30 p-3.5 text-xs leading-relaxed">
              <p className="whitespace-pre-wrap break-words">{shownText}</p>
              {needCollapse && (
                <button
                  type="button"
                  className="mt-2 text-xs text-primary font-medium underline underline-offset-2 hover:text-primary/80"
                  onClick={() => setExpanded((v) => !v)}
                >
                  {expanded ? "收起全文" : "展开全文"}
                </button>
              )}
            </div>
          )}
          <Textarea
            placeholder="填写审核意见（退回时建议填写修改指导）"
            value={comment}
            disabled={submitting}
            onChange={(e) => onCommentChange(e.target.value)}
            rows={2}
            className="text-xs"
          />
          <div className="flex gap-2">
            <Button size="sm" variant="success" disabled={submitting || previewLoading || !!previewError} isLoading={submitting} onClick={() => onAction(note.id, "approve")} className="shadow-subtle">
              <CheckCircle className="mr-1 h-3.5 w-3.5" />通过
            </Button>
            <Button size="sm" variant="destructive" disabled={submitting || previewLoading || !!previewError} onClick={() => onAction(note.id, "return")} className="shadow-subtle">
              <XCircle className="mr-1 h-3.5 w-3.5" />退回
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

export default function ApprovalsPage() {
  const { id } = useParams();
  const projectId = Number(id);
  const router = useRouter();
  const token = useAuthStore((s) => s.token);
  const pendingNotes = useProjectStore((s) => s.pendingNotes);
  const files = useProjectStore((s) => s.files);
  const filesComplete = useProjectStore((s) => s.filesComplete);
  const members = useProjectStore((s) => s.members);
  const templates = useProjectStore((s) => s.templates);
  const loadBaseProjectData = useProjectStore((s) => s.loadBaseProjectData);
  const reviewFile = useProjectStore((s) => s.reviewFile);
  const [comment, setComment] = useState<Record<number, string>>({});
  const [fileComment, setFileComment] = useState<Record<number, string>>({});
  const [busyNoteIds, setBusyNoteIds] = useState<Record<number, boolean>>({});
  const [busyFileIds, setBusyFileIds] = useState<Record<number, boolean>>({});
  const [error, setError] = useState("");
  const b = useProjectStore((s) => s.busy);
  const feedback = useActionFeedback();

  const handleError = (msg: string) => {
    if (msg.includes("登录")) {
      router.push("/login");
      return;
    }
    setError(msg);
  };

  const handleAction = async (noteId: number, action: "approve" | "return") => {
    if (!token || busyNoteIds[noteId]) return;
    // 退回时缺少意见仅给软提示，不阻断提交，后端行为保持不变。
    if (action === "return" && !(comment[noteId] || "").trim()) {
      toast.info("建议填写退回原因，帮助记录人快速定位修订点");
    }
    setBusyNoteIds((current) => ({ ...current, [noteId]: true }));
    try {
      const fn = action === "approve" ? useProjectStore.getState().approveNote : useProjectStore.getState().returnNote;
      await fn(token, noteId, comment[noteId] || "");
      setComment((c) => { const n = { ...c }; delete n[noteId]; return n; });
      await loadBaseProjectData(token, projectId, { silent: true });
      feedback.success(action === "approve" ? "已通过" : "已退回");
    } catch (e) {
      const msg = getErrorMessage(e, "操作失败");
      handleError(msg);
      feedback.error(msg);
    } finally {
      setBusyNoteIds((current) => {
        const next = { ...current };
        delete next[noteId];
        return next;
      });
    }
  };

  const handleFileAction = async (fileId: number, action: "approve" | "reject") => {
    if (!token || busyFileIds[fileId]) return;
    setBusyFileIds((current) => ({ ...current, [fileId]: true }));
    try {
      const reviewed = await reviewFile(token, fileId, action, fileComment[fileId] || "");
      setFileComment((current) => {
        const next = { ...current };
        delete next[fileId];
        return next;
      });
      await loadBaseProjectData(token, projectId, { silent: true });
      feedback.success(action === "approve" ? "资料已通过" : "资料已拒绝");
      if (action === "approve" && reviewed.knowledge_sync_status === "failed") {
        const message = `资料已通过审核，知识库同步失败；请进入资料页重试。${reviewed.knowledge_sync_message || ""}`;
        handleError(message);
        feedback.error(message);
      }
    } catch (e) {
      const msg = getErrorMessage(e, "资料审核失败");
      handleError(msg);
      feedback.error(msg);
    } finally {
      setBusyFileIds((current) => {
        const next = { ...current };
        delete next[fileId];
        return next;
      });
    }
  };

  if (b) return <ApprovalsListSkeleton />;

  const projectPending = pendingNotes.filter((n) => n.project_id === projectId);
  const projectPendingFiles = files.filter((file) => (
    file.project_id === projectId
    && file.file_category === "knowledge_document"
    && file.status === "uploaded"
  ));

  if (filesComplete && projectPending.length === 0 && projectPendingFiles.length === 0) {
    return (
      <Card className="border-dashed">
        <CardContent className="flex flex-col items-center justify-center py-12 text-center">
          {error && <p role="alert" className="mb-3 text-sm text-destructive">{error}</p>}
          <FileCheck className="h-12 w-12 text-muted-foreground/50 mb-4" />
          <p className="text-lg font-medium text-muted-foreground">所有笔记和资料已审批完毕</p>
          <p className="text-sm text-muted-foreground/70 mt-1">新笔记或知识资料提交审批后将在此显示</p>
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-4">
      {!filesComplete && <p role="alert" className="text-sm text-destructive">资料列表尚未完整加载，无法确认全部审批状态，请刷新后重试。</p>}
      {error && (
        <p className="rounded-md bg-destructive/10 px-4 py-2 text-sm text-destructive">
          {error}
          <button className="ml-2 underline" onClick={() => setError("")}>关闭</button>
        </p>
      )}
      {projectPending.map((note) => (
        <ApprovalCard
          key={note.id}
          token={token || ""}
          note={note}
          members={members}
          templates={templates}
          comment={comment[note.id] || ""}
          submitting={Boolean(busyNoteIds[note.id])}
          onCommentChange={(value) => setComment((c) => ({ ...c, [note.id]: value }))}
          onAction={handleAction}
        />
      ))}
      {projectPendingFiles.map((file) => (
        <FileApprovalCard
          key={file.id}
          file={file}
          comment={fileComment[file.id] || ""}
          submitting={Boolean(busyFileIds[file.id])}
          onCommentChange={(value) => setFileComment((current) => ({ ...current, [file.id]: value }))}
          onAction={handleFileAction}
        />
      ))}
    </div>
  );
}
