import { useState } from "react";
import { Check, Copy, Download } from "lucide-react";

interface DiffViewerProps {
  patch: string;
  taskId: string;
}

export function DiffViewer({ patch, taskId }: DiffViewerProps) {
  const [copied, setCopied] = useState(false);

  const lines = patch.split(/\r?\n/);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(patch);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      // Clipboard blocked in non-secure context; download remains available.
    }
  };

  const handleDownload = () => {
    const blob = new Blob([patch], { type: "text/x-diff;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${taskId}.patch`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div>
      <div className="row-inline" style={{ justifyContent: "space-between", marginBottom: 6 }}>
        <span className="field-label">已审核 Git Patch</span>
        <div className="row-inline" style={{ gap: 6 }}>
          <button type="button" className="btn" onClick={handleCopy}>
            {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
            {copied ? "已复制" : "复制"}
          </button>
          <button type="button" className="btn" onClick={handleDownload}>
            <Download size={13} aria-hidden="true" />
            下载 .patch
          </button>
        </div>
      </div>
      <div className="diff-box scroller" role="region" aria-label="Git 补丁代码差异">
        {lines.map((line, index) => {
          let cls = "diff-line";
          if (line.startsWith("+") && !line.startsWith("+++")) cls += " add";
          else if (line.startsWith("-") && !line.startsWith("---")) cls += " del";
          else if (line.startsWith("@@") || line.startsWith("diff ") || line.startsWith("index ")) cls += " hunk";
          return (
            <div key={index} className={cls}>
              {line || " "}
            </div>
          );
        })}
      </div>
    </div>
  );
}
