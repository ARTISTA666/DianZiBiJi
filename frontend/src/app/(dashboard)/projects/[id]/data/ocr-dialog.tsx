"use client";

import type { ReactNode } from "react";
import { Send } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { OcrJobResult, StoredFile } from "@/lib/api";

interface OcrDialogProps {
  file: StoredFile | null;
  result: OcrJobResult | null;
  draft: string;
  busy: boolean;
  canReview: boolean;
  onDraftChange: (value: string) => void;
  onConfirm: () => void;
  /** 关闭对话框（Radix open 变化回调，仅 open=false 时触发清理） */
  onOpenChange: (open: boolean) => void;
}

const isTableRow = (line: string): boolean => {
  const s = line.trim();
  return s.startsWith("|") && s.endsWith("|") && s.split("|").length >= 3;
};

const isTableDivider = (line: string): boolean => {
  const cells = line.trim().slice(1, -1).split("|").map((c) => c.trim());
  return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
};

const splitTableCells = (line: string): string[] =>
  line.trim().slice(1, -1).split("|").map((c) => c.trim());

/** 将 OCR 识别文本中的标准 Markdown 表格渲染为对齐表格，其余正文保留换行展示 */
function renderOcrPreview(rawText: string): ReactNode {
  const lines = rawText.split(/\r?\n/);
  const nodes: ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    if (i + 1 < lines.length && isTableRow(lines[i]) && isTableDivider(lines[i + 1])) {
      const headers = splitTableCells(lines[i]);
      const rows: string[][] = [];
      let j = i + 2;
      while (j < lines.length && isTableRow(lines[j])) {
        rows.push(splitTableCells(lines[j]));
        j += 1;
      }
      nodes.push(
        <div key={`ocr-tbl-${i}`} className="my-1.5 overflow-x-auto rounded border border-border/80 bg-background">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b bg-muted/50">
                {headers.map((cell, ci) => (
                  <th key={ci} className="border-r last:border-r-0 px-2.5 py-1.5 font-medium text-foreground">
                    {cell || "\u00A0"}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, ri) => (
                <tr key={ri} className="border-b last:border-b-0">
                  {headers.map((_, ci) => (
                    <td key={ci} className="border-r last:border-r-0 px-2.5 py-1 text-foreground">
                      {row[ci] || "\u00A0"}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      i = j;
      continue;
    }

    const paraLines: string[] = [];
    const start = i;
    while (i < lines.length && !(i + 1 < lines.length && isTableRow(lines[i]) && isTableDivider(lines[i + 1]))) {
      paraLines.push(lines[i]);
      i += 1;
    }
    nodes.push(
      <div key={`ocr-txt-${start}`} className="whitespace-pre-wrap">
        {paraLines.join("\n")}
      </div>,
    );
  }

  return <div className="space-y-1.5">{nodes}</div>;
}

export function OcrDialog({
  file,
  result,
  draft,
  busy,
  canReview,
  onDraftChange,
  onConfirm,
  onOpenChange,
}: OcrDialogProps) {
  return (
    <Dialog open={!!file} onOpenChange={onOpenChange}>
      {file && (
        <DialogContent className="max-w-2xl">
          <DialogHeader><DialogTitle>OCR — {file.original_filename}</DialogTitle></DialogHeader>
          <div className="space-y-4">
            {busy ? (
              <div className="space-y-1">
                <p className="text-sm text-muted-foreground">加载 OCR 结果...</p>
                <p className="text-xs text-muted-foreground">图片文本识别通常需要数十秒，请勿关闭窗口</p>
              </div>
            ) : (
              <>
                <div className="space-y-2">
                  <p className="text-sm font-medium">识别文本</p>
                  <div className="rounded-md border bg-muted/30 p-3 text-sm max-h-60 overflow-y-auto">
                    {result?.raw_text ? renderOcrPreview(result.raw_text) : null}
                  </div>
                </div>
                <div className="space-y-2">
                  <p className="text-sm font-medium">校对文本</p>
                  <Textarea
                    aria-label="OCR 校对文本"
                    rows={7}
                    value={draft}
                    onChange={(e) => onDraftChange(e.target.value)}
                    readOnly={result?.review_status === "confirmed" || !canReview}
                  />
                </div>
                {result?.review_status === "confirmed" ? (
                  <p className="rounded-md bg-success/10 px-3 py-2 text-center text-sm text-success">该结果已确认签名</p>
                ) : canReview ? (
                  <Button className="w-full" onClick={onConfirm} disabled={!result || !draft.trim()}>
                    <Send className="mr-2 h-4 w-4" />确认校对并签名
                  </Button>
                ) : (
                  <p className="text-sm text-muted-foreground">仅具审核权限的成员可以确认校对文本。</p>
                )}
              </>
            )}
          </div>
        </DialogContent>
      )}
    </Dialog>
  );
}
