"use client";

import { useRef, useState, useCallback, FormEvent, useEffect } from "react";
import { useParams } from "next/navigation";
import { useAuthStore, useProjectStore } from "@/stores";
import {
  getNote,
  getNoteVersions,
  getNoteApprovals,
  getNoteFiles,
  uploadFile,
  type NoteVersion,
  type NoteApproval,
  type StoredFile,
  type Template,
} from "@/lib/api";
import { getErrorMessage } from "@/lib/utils";
import { useConfirmDialog } from "@/hooks/use-confirm-dialog";
import { useActionFeedback } from "@/hooks/use-action-feedback";
import { NotesListSkeleton } from "@/components/skeletons";
import { ErrorBanner } from "@/components/shared/error-banner";
import { NoteFilters } from "./note-filters";
import { NoteFormDialog, type NoteFormData } from "./note-form-dialog";
import { NoteDetailDialog, type NoteItem } from "./note-detail-dialog";
import { NoteListSection } from "./note-list-section";

const emptyForm: NoteFormData = {
  title: "",
  experiment_type: "",
  template_id: null,
  experiment_date: "",
  fixed_fields_json: {},
  content_text: "",
};

const NOTES_PER_PAGE = 10;
const LAST_TEMPLATE_NONE = "__none__";
const DEFAULT_FREEFORM_EXPERIMENT_TYPE = "通用实验";

function projectTemplatePreferenceKey(projectId: number) {
  return `eln.project-last-template:${projectId}`;
}

function resolveDefaultNoteTemplate(
  templates: Template[],
  projectNotes: Array<{ template_id?: number | null; experiment_type?: string | null }>,
  project: { name?: string | null; description?: string | null } | null | undefined,
  preferredTemplateRaw?: string | null,
): { template?: Template; experimentType: string } {
  // 1. 优先沿用本项目上一次保存笔记时使用的模板偏好（含主动选“不使用模板”）
  if (preferredTemplateRaw === LAST_TEMPLATE_NONE) {
    return { template: undefined, experimentType: DEFAULT_FREEFORM_EXPERIMENT_TYPE };
  }
  if (preferredTemplateRaw) {
    const preferredId = Number(preferredTemplateRaw);
    const preferred = templates.find((item) => item.id === preferredId);
    if (preferred) {
      return { template: preferred, experimentType: preferred.experiment_type };
    }
  }

  // 2. 其次沿用当前项目已有笔记最近使用的有效模板
  for (const note of projectNotes) {
    if (note.template_id != null) {
      const matched = templates.find((item) => item.id === note.template_id);
      if (matched) {
        return { template: matched, experimentType: matched.experiment_type };
      }
    }
  }
  for (const note of projectNotes) {
    const noteType = note.experiment_type?.trim().toLowerCase();
    if (!noteType) continue;
    const matched = templates.find(
      (item) =>
        item.experiment_type.trim().toLowerCase() === noteType
        || item.name.trim().toLowerCase() === noteType,
    );
    if (matched) {
      return { template: matched, experimentType: matched.experiment_type };
    }
  }

  // 3. 空项目按项目名称或描述关键词匹配最贴合的模板（例如含 PCR 的项目）
  const projectText = `${project?.name || ""} ${project?.description || ""}`.toLowerCase();
  if (projectText.trim()) {
    let best: Template | undefined;
    let bestScore = 0;
    for (const template of templates) {
      const tokens = [template.name, template.experiment_type]
        .flatMap((text) => [text, ...text.split(/[\s/、，,|]+/)])
        .map((token) => token.trim().toLowerCase())
        .filter((token) => token.length >= 2);
      let score = 0;
      for (const token of new Set(tokens)) {
        if (projectText.includes(token)) {
          score = Math.max(score, token.length);
        }
      }
      if (score > bestScore) {
        bestScore = score;
        best = template;
      }
    }
    if (best) {
      return { template: best, experimentType: best.experiment_type };
    }
  }

  // 4. 均未命中时不强行默认第一个模板，改用无模板与可编辑默认实验类型
  return { template: undefined, experimentType: DEFAULT_FREEFORM_EXPERIMENT_TYPE };
}

// 审批流转操作成功后的反馈文案（纯前端提示，不影响后端行为）。
const actionSuccessText: Record<string, string> = {
  submit: "已提交审核",
  approve: "已审批通过",
  return: "已退回",
  archive: "已归档",
  void: "已作废",
};

export default function ProjectNotesPage() {
  const { id } = useParams();
  const projectId = Number(id);
  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const notes = useProjectStore((s) => s.notes);
  const members = useProjectStore((s) => s.members);
  const selectedProject = useProjectStore((s) => s.selectedProject);
  const notesTotal = useProjectStore((s) => s.notesTotal);
  const templates = useProjectStore((s) => s.templates);
  const busy = useProjectStore((s) => s.busy);
  const updateNote = useProjectStore((s) => s.updateNote);
  const createNote = useProjectStore((s) => s.createNote);
  const loadNotesPaginated = useProjectStore((s) => s.loadNotesPaginated);
  const submitNote = useProjectStore((s) => s.submitNote);
  const approveNote = useProjectStore((s) => s.approveNote);
  const returnNote = useProjectStore((s) => s.returnNote);
  const archiveNote = useProjectStore((s) => s.archiveNote);
  const voidNote = useProjectStore((s) => s.voidNote);
  const feedback = useActionFeedback();

  const membership = members.find((m) => m.user_id === user?.id);
  const canReview = user?.role === "super_admin"
    || (selectedProject?.owner_user_id != null && selectedProject.owner_user_id === user?.id)
    || membership?.can_manage === true
    || membership?.can_review === true
    || membership?.project_role === "owner";
  const canWrite = user?.role === "super_admin" || membership?.can_write === true;

  // Filter / search / sort state
  const [statusFilter, setStatusFilter] = useState("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [sortBy, setSortBy] = useState("updated_desc");
  const [currentPage, setCurrentPage] = useState(0);

  // Note form
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingNote, setEditingNote] = useState<number | null>(null);
  const [form, setForm] = useState<NoteFormData>(emptyForm);
  const [pendingImages, setPendingImages] = useState<File[]>([]);
  const [pendingAttachments, setPendingAttachments] = useState<File[]>([]);

  // Detail / versions / approvals
  const [detailNote, setDetailNote] = useState<NoteItem | null>(null);
  const [versions, setVersions] = useState<NoteVersion[]>([]);
  const [approvals, setApprovals] = useState<NoteApproval[]>([]);
  const [attachments, setAttachments] = useState<StoredFile[]>([]);
  const [uploadingAttachments, setUploadingAttachments] = useState(false);
  const [attachmentUploadError, setAttachmentUploadError] = useState("");
  const [comment, setComment] = useState("");
  const detailRequestEpoch = useRef(0);
  const handledQueryNoteKey = useRef<string | null>(null);

  // Error
  const [error, setError] = useState("");

  // Saving state
  const [saving, setSaving] = useState(false);
  const savingActive = useRef(false);
  const contextEpoch = useRef(0);
  const formContext = useRef<string | null>(null);
  const contextKey = JSON.stringify([projectId, token, user?.id]);
  const draftReady = useRef(false);
  const draftKey = `eln.note-draft:${projectId}:${editingNote ?? "new"}`;

  useEffect(() => {
    contextEpoch.current += 1;
    detailRequestEpoch.current += 1;
    handledQueryNoteKey.current = null;
    savingActive.current = false;
    formContext.current = null;
    draftReady.current = false;
    setSaving(false);
    setDialogOpen(false);
    setEditingNote(null);
    setForm(emptyForm);
    setPendingImages([]);
    setPendingAttachments([]);
    setError("");
    setDetailNote(null);
    setVersions([]);
    setApprovals([]);
    setAttachments([]);
    setUploadingAttachments(false);
    setAttachmentUploadError("");
    setComment("");
    return () => {
      contextEpoch.current += 1;
      detailRequestEpoch.current += 1;
    };
  }, [projectId, token, user?.id]);

  const contextGuard = () => {
    const requestEpoch = contextEpoch.current;
    const userId = user?.id;
    return () => requestEpoch === contextEpoch.current
      && useAuthStore.getState().token === token
      && useAuthStore.getState().user?.id === userId
      && useProjectStore.getState().selectedProjectId === projectId;
  };

  useEffect(() => {
    if (!dialogOpen || formContext.current !== contextKey) {
      draftReady.current = false;
      return;
    }
    draftReady.current = false;
    try {
      const saved = window.localStorage.getItem(draftKey);
      if (saved) {
        const parsed = JSON.parse(saved) as Partial<NoteFormData>;
        setForm((current) => ({
          ...current,
          ...parsed,
          fixed_fields_json: parsed.fixed_fields_json ?? current.fixed_fields_json,
        }));
      }
    } catch {
      // A malformed or unavailable local draft must not block normal editing.
    }
    draftReady.current = true;
  }, [dialogOpen, draftKey, contextKey]);

  useEffect(() => {
    if (!dialogOpen || !draftReady.current || formContext.current !== contextKey) return;
    try {
      window.localStorage.setItem(draftKey, JSON.stringify(form));
    } catch {
      // Local storage is best effort; the explicit save remains authoritative.
    }
  }, [dialogOpen, draftKey, form, contextKey]);

  // Confirm dialog
  const { confirm, ConfirmDialog } = useConfirmDialog();

  // 搜索输入框：供快捷键 "/" 聚焦
  const searchInputRef = useRef<HTMLInputElement>(null);

  // Load notes with current filters
  const fetchNotes = useCallback(() => {
    if (!token) return;
    const skip = currentPage * NOTES_PER_PAGE;
    const params: { skip: number; limit: number; status?: string; search?: string; sort?: string } = {
      skip,
      limit: NOTES_PER_PAGE,
      search: searchQuery.trim() || undefined,
      sort: sortBy,
    };
    if (statusFilter !== "all") params.status = statusFilter;
    loadNotesPaginated(token, projectId, params);
  }, [token, projectId, currentPage, statusFilter, searchQuery, sortBy, loadNotesPaginated]);

  // Re-fetch when page, filter, search, or sort changes.
  useEffect(() => {
    fetchNotes();
  }, [fetchNotes]);

  const handleStatusChange = (value: string) => {
    setStatusFilter(value);
    setCurrentPage(0);
  };

  const handleSearchChange = (value: string) => {
    setSearchQuery(value);
    setCurrentPage(0);
  };

  const handleSortChange = (value: string) => {
    setSortBy(value);
    setCurrentPage(0);
  };

  const formForTemplate = (
    template: Template | undefined,
    fallbackExperimentType = DEFAULT_FREEFORM_EXPERIMENT_TYPE,
  ): NoteFormData => ({
    ...emptyForm,
    template_id: template?.id ?? null,
    experiment_type: template?.experiment_type ?? fallbackExperimentType,
    fixed_fields_json: Object.fromEntries(
      (template?.schema_json.fields ?? []).map((field) => [field.key, ""]),
    ),
  });

  const resetForm = () => {
    contextEpoch.current += 1;
    savingActive.current = false;
    setSaving(false);
    formContext.current = null;
    setForm(emptyForm);
    setEditingNote(null);
    setPendingImages([]);
    setPendingAttachments([]);
    setError("");
  };

  const openNew = useCallback(() => {
    contextEpoch.current += 1;
    savingActive.current = false;
    setSaving(false);
    formContext.current = contextKey;
    let preferredTemplateRaw: string | null = null;
    try {
      preferredTemplateRaw = window.localStorage.getItem(projectTemplatePreferenceKey(projectId));
    } catch {
      // Ignore unavailable storage and fall back to project notes/metadata.
    }
    const resolved = resolveDefaultNoteTemplate(templates, notes, selectedProject, preferredTemplateRaw);
    setForm(formForTemplate(resolved.template, resolved.experimentType));
    setEditingNote(null);
    setPendingImages([]);
    setPendingAttachments([]);
    setError("");
    setDialogOpen(true);
  }, [templates, notes, selectedProject, projectId, contextKey]);

  const openEdit = async (note: NoteItem) => {
    if (!token) return;
    const isCurrent = contextGuard();
    if (!isCurrent()) return;
    setError("");
    try {
      const vs = await getNoteVersions(token, note.id);
      if (!isCurrent()) return;
      const latest = vs[0];
      if (!latest) throw new Error("未找到可编辑的笔记版本");
      const text = (latest.content_json?.text as string)
        || (latest.content_json?.content as string)
        || "";
      detailRequestEpoch.current += 1;
      contextEpoch.current += 1;
      savingActive.current = false;
      setSaving(false);
      formContext.current = contextKey;
      setDetailNote(null);
      setEditingNote(note.id);
      setPendingImages([]);
      setPendingAttachments([]);
      setForm({
        title: note.title,
        experiment_type: note.experiment_type,
        template_id: note.template_id,
        experiment_date: note.experiment_date || "",
        fixed_fields_json: latest.fixed_fields_json ?? {},
        content_text: text,
      });
      setDialogOpen(true);
    } catch (e) {
      if (isCurrent()) setError(getErrorMessage(e, "笔记内容加载失败，未进入编辑模式"));
    }
  };

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    if (!token || !user || saving || savingActive.current) return;
    const isCurrent = contextGuard();
    if (!isCurrent()) return;
    savingActive.current = true;
    setError("");
    setSaving(true);
    try {
      const payload = {
        title: form.title,
        experiment_type: form.experiment_type,
        experiment_date: form.experiment_date || undefined,
        template_id: form.template_id,
        fixed_fields_json: form.fixed_fields_json,
        content_json: { text: form.content_text },
      };
      let targetNoteId = editingNote;
      if (editingNote) {
        await updateNote(token, editingNote, payload);
        if (!isCurrent()) return;
      } else {
        const created = await createNote(token, {
          project_id: projectId,
          ...payload,
        });
        if (!isCurrent()) return;
        targetNoteId = created.id;
        // Creation already committed. Retrying attachments must edit this same note.
        setEditingNote(created.id);
        try {
          window.localStorage.setItem(`eln.note-draft:${projectId}:${created.id}`, JSON.stringify(form));
          window.localStorage.removeItem(`eln.note-draft:${projectId}:new`);
        } catch {
          // The server identity is retained even when local drafts are unavailable.
        }
      }
      try {
        window.localStorage.setItem(
          projectTemplatePreferenceKey(projectId),
          form.template_id ? String(form.template_id) : LAST_TEMPLATE_NONE,
        );
      } catch {
        // Template preference persistence is best effort.
      }
      fetchNotes();

      // Retain only failed attachments so a retry cannot duplicate successful uploads.
      const uploadedImageCount = pendingImages.length;
      const uploadedAttachmentCount = pendingAttachments.length;
      const queuedUploads = [
        ...pendingImages.map((file) => ({ kind: "image" as const, file })),
        ...pendingAttachments.map((file) => ({ kind: "attachment" as const, file })),
      ];
      if (queuedUploads.length > 0 && targetNoteId) {
        const uploads = await Promise.allSettled(
          queuedUploads.map(({ file }) =>
            uploadFile(token, projectId, file, targetNoteId, "note_attachment")
          )
        );
        if (!isCurrent()) return;
        const successfulImages = new Set(
          queuedUploads
            .filter((item, index) => item.kind === "image" && uploads[index].status === "fulfilled")
            .map((item) => item.file),
        );
        const successfulAttachments = new Set(
          queuedUploads
            .filter((item, index) => item.kind === "attachment" && uploads[index].status === "fulfilled")
            .map((item) => item.file),
        );
        setPendingImages((current) => current.filter((file) => !successfulImages.has(file)));
        setPendingAttachments((current) => current.filter((file) => !successfulAttachments.has(file)));
        if (successfulImages.size > 0 || successfulAttachments.size > 0) {
          useProjectStore.getState().invalidateCache?.();
        }
        const failedImages = uploads.filter(
          (result, index) => queuedUploads[index].kind === "image" && result.status === "rejected",
        );
        const failedAttachments = uploads.filter(
          (result, index) => queuedUploads[index].kind === "attachment" && result.status === "rejected",
        );
        const firstFailed = [...failedImages, ...failedAttachments][0];
        if (firstFailed && firstFailed.status === "rejected") {
          const failureParts: string[] = [];
          if (failedImages.length > 0) failureParts.push(`${failedImages.length} 张图片`);
          if (failedAttachments.length > 0) failureParts.push(`${failedAttachments.length} 个附件`);
          const reason = getErrorMessage(
            firstFailed.reason,
            failedImages.length > 0 && failedAttachments.length === 0 ? "图片上传失败" : "附件上传失败",
          );
          throw new Error(`笔记已保存，${failureParts.join("、")}上传失败；再次保存仅重试失败文件。${reason}`);
        }
      }

      try {
        window.localStorage.removeItem(`eln.note-draft:${projectId}:${editingNote ?? "new"}`);
        window.localStorage.removeItem(`eln.note-draft:${projectId}:${targetNoteId}`);
      } catch {
        // Local storage can be unavailable in private browsing; the server save still stands.
      }
      setDialogOpen(false);
      resetForm();
      fetchNotes();
      const uploadedParts: string[] = [];
      if (uploadedImageCount > 0) uploadedParts.push(`${uploadedImageCount} 张图片`);
      if (uploadedAttachmentCount > 0) uploadedParts.push(`${uploadedAttachmentCount} 个附件`);
      feedback.success(
        uploadedParts.length > 0
          ? `笔记已保存，已成功上传 ${uploadedParts.join("、")}`
          : "笔记已保存"
      );
    } catch (e) {
      if (isCurrent()) setError(getErrorMessage(e, "保存失败"));
    } finally {
      if (isCurrent()) {
        savingActive.current = false;
        setSaving(false);
      }
    }
  };

  const doAction = async (action: string, noteId: number) => {
    if (!token) return;
    try {
      if (action === "submit") await submitNote(token, noteId);
      else if (action === "approve") await approveNote(token, noteId, comment);
      else if (action === "return") await returnNote(token, noteId, comment);
      else if (action === "archive") await archiveNote(token, noteId);
      else if (action === "void") await voidNote(token, noteId, comment);
      setComment("");
      setDetailNote(null);
      fetchNotes();
      if (actionSuccessText[action]) feedback.success(actionSuccessText[action]);
    } catch (e) {
      setError(getErrorMessage(e, "操作失败"));
    }
  };

  const handleAction = (action: string, noteId: number) => {
    if (action === "archive") {
      confirm("归档笔记", "确定要归档此笔记吗？归档后笔记将变为只读状态。", () => doAction(action, noteId));
    } else if (action === "void") {
      confirm("作废笔记", "确定要作废此笔记吗？此操作不可恢复。", () => doAction(action, noteId));
    } else if (action === "return") {
      confirm("退回笔记", "确定要退回此笔记进行修改吗？", () => doAction(action, noteId));
    } else {
      doAction(action, noteId);
    }
  };

  const showDetail = useCallback(async (note: NoteItem) => {
    const requestEpoch = ++detailRequestEpoch.current;
    setDetailNote(note);
    setComment("");
    setVersions([]);
    setApprovals([]);
    setAttachments([]);
    setUploadingAttachments(false);
    setAttachmentUploadError("");
    setError("");
    if (token) {
      try {
        const [vs, as, fs] = await Promise.all([
          getNoteVersions(token, note.id),
          getNoteApprovals(token, note.id),
          getNoteFiles(token, note.id),
        ]);
        if (requestEpoch !== detailRequestEpoch.current) return;
        setVersions(vs);
        setApprovals(as);
        setAttachments(fs);
      } catch (e) {
        if (requestEpoch === detailRequestEpoch.current) {
          setError(getErrorMessage(e, "笔记详情加载失败"));
        }
      }
    }
  }, [token]);

  // 支持从资料页点击“关联笔记”携带 ?note_id= 直接打开对应笔记详情弹窗。
  useEffect(() => {
    if (!token || typeof window === "undefined") return;
    const raw = new URLSearchParams(window.location.search || "").get("note_id")?.trim() || "";
    if (!/^\d+$/.test(raw)) return;
    const targetId = Number(raw);
    const key = `${projectId}:${targetId}`;
    if (handledQueryNoteKey.current === key) return;
    const loaded = notes.find((item) => item.id === targetId);
    if (loaded) {
      handledQueryNoteKey.current = key;
      void showDetail(loaded);
      return;
    }
    if (typeof getNote !== "function") return;
    handledQueryNoteKey.current = key;
    const isCurrent = contextGuard();
    getNote(token, targetId)
      .then((note) => {
        if (isCurrent() && note.project_id === projectId) {
          void showDetail(note);
        }
      })
      .catch(() => {
        // 目标笔记不存在或无权访问时静默留在笔记列表，不打断正常浏览。
      });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token, projectId, notes, showDetail]);

  const handleDetailUploadAttachments = async (noteId: number, files: File[]) => {
    if (!token || !canWrite || files.length === 0 || uploadingAttachments) return;
    const isCurrent = contextGuard();
    const requestEpoch = detailRequestEpoch.current;
    if (!isCurrent()) return;
    setUploadingAttachments(true);
    setAttachmentUploadError("");
    try {
      const results = await Promise.allSettled(
        files.map((file) => uploadFile(token, projectId, file, noteId, "note_attachment")),
      );
      if (!isCurrent() || requestEpoch !== detailRequestEpoch.current) return;
      const succeeded = results.filter((item) => item.status === "fulfilled").length;
      const failed = results
        .map((result, index) => ({ result, file: files[index] }))
        .filter((item): item is { result: PromiseRejectedResult; file: File } => item.result.status === "rejected");
      if (succeeded > 0) {
        useProjectStore.getState().invalidateCache?.();
        try {
          const refreshed = await getNoteFiles(token, noteId);
          if (isCurrent() && requestEpoch === detailRequestEpoch.current) {
            setAttachments(refreshed);
          }
        } catch {
          // Upload already succeeded on the server; preserve success feedback even if refresh fails.
        }
      }
      if (failed.length > 0) {
        const names = failed.map((item) => item.file.name).join("、");
        const reason = getErrorMessage(failed[0].result.reason, "请重试");
        setAttachmentUploadError(
          succeeded > 0
            ? `已上传 ${succeeded} 个附件，以下文件失败（${names}）：${reason}`
            : `上传附件失败（${names}）：${reason}`,
        );
      } else if (succeeded > 0) {
        feedback.success(`已为当前笔记上传 ${succeeded} 个附件`);
      }
    } finally {
      if (isCurrent() && requestEpoch === detailRequestEpoch.current) {
        setUploadingAttachments(false);
      }
    }
  };

  // 页面快捷键：N 新建笔记、/ 聚焦搜索框。
  // 守卫：输入态（input/textarea/select/contentEditable）、组合键、对话框打开时均不触发。
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const target = e.target;
      if (target instanceof HTMLElement
        && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT" || target.isContentEditable)) return;
      // Radix 对话框（含确认弹窗）打开时禁用快捷键。
      // 限定 data-state="open"：Radix 关闭后内容节点会短暂残留（data-state="closed"，退出动画期），不应继续屏蔽。
      if (document.querySelector('[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"]')) return;
      if (e.key === "n" || e.key === "N") {
        if (canWrite) {
          // 阻止默认行为，避免按键字符在对话框打开、焦点移到标题输入框后被写入。
          e.preventDefault();
          openNew();
        }
      } else if (e.key === "/") {
        e.preventDefault();
        searchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [canWrite, openNew]);

  if (busy) return <NotesListSkeleton />;

  return (
    <div className="space-y-4">
      {error && <ErrorBanner message={error} />}

      {/* 操作栏：状态筛选 + 搜索 + 排序 */}
      <NoteFilters
        searchQuery={searchQuery}
        onSearchChange={handleSearchChange}
        statusFilter={statusFilter}
        onStatusChange={handleStatusChange}
        sortBy={sortBy}
        onSortChange={handleSortChange}
        onNewNote={openNew}
        canWrite={canWrite}
        searchInputRef={searchInputRef}
      />

      {/* 笔记列表 + 分页 */}
      <NoteListSection
        notes={notes}
        total={notesTotal}
        page={currentPage}
        onPageChange={setCurrentPage}
        onSelectNote={showDetail}
      />

      {/* 新建/编辑 Dialog */}
      <NoteFormDialog
        open={dialogOpen}
        onOpenChange={(o) => { if (!o) resetForm(); setDialogOpen(o); }}
        editingNote={editingNote}
        templates={templates}
        form={form}
        onFormChange={setForm}
        onSave={handleSave}
        busy={saving}
        error={error}
        pendingImages={pendingImages}
        onPendingImagesChange={setPendingImages}
        pendingAttachments={pendingAttachments}
        onPendingAttachmentsChange={setPendingAttachments}
      />

      {/* 详情 Dialog */}
      <NoteDetailDialog
        open={!!detailNote}
        onOpenChange={(o) => {
          if (!o) {
            detailRequestEpoch.current += 1;
            setDetailNote(null);
            setVersions([]);
            setApprovals([]);
            setAttachments([]);
            setUploadingAttachments(false);
            setAttachmentUploadError("");
          }
        }}
        note={detailNote}
        projectId={projectId}
        comment={comment}
        onCommentChange={setComment}
        onAction={handleAction}
        onEdit={openEdit}
        versions={versions}
        approvals={approvals}
        attachments={attachments}
        members={members}
        templates={templates}
        canReview={canReview}
        canWrite={canWrite}
        onUploadAttachments={handleDetailUploadAttachments}
        uploadingAttachments={uploadingAttachments}
        attachmentUploadError={attachmentUploadError}
      />

      {ConfirmDialog}
    </div>
  );
}
