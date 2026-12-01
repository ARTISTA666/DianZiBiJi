"use client";

import { Download, Loader2 } from "lucide-react";
import { useState } from "react";
import { downloadOriginalFile, type StoredFile } from "@/lib/api";
import { getErrorMessage } from "@/lib/utils";

export function FileDownloadButton({ file }: { file: Pick<StoredFile, "id" | "original_filename"> }) {
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState("");
  const label = `下载原件 ${file.original_filename}`;

  async function download() {
    setDownloading(true);
    setError("");
    try {
      const blob = await downloadOriginalFile(file.id);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = file.original_filename;
      document.body.appendChild(link);
      try {
        link.click();
      } finally {
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch (e) {
      setError(`下载原件失败：${getErrorMessage(e, "请重试")}`);
    } finally {
      setDownloading(false);
    }
  }

  return (
    <div className="min-w-0">
      <button
        type="button"
        aria-label={label}
        title={label}
        aria-busy={downloading}
        disabled={downloading}
        onClick={download}
        className="inline-flex max-w-full items-center gap-2 rounded text-left text-sm font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
      >
        <span className="min-w-0 truncate">{file.original_filename}</span>
        {downloading
          ? <Loader2 className="size-4 shrink-0 animate-spin" aria-hidden="true" />
          : <Download className="size-4 shrink-0" aria-hidden="true" />}
        <span className="shrink-0 text-xs">{downloading ? "正在下载" : "下载原件"}</span>
      </button>
      {error && <p role="alert" className="mt-1 text-xs text-destructive">{error}</p>}
    </div>
  );
}
