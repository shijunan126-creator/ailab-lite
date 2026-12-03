"use client";

import { useState } from "react";
import type { PdfSelection } from "./pdf-document";

/** The actions over a selection in a printed page: quote it, or ask about it. The side pane and the
 * full-screen viewer share this one bar, so a selection behaves and looks the same in both. */
export default function PdfSelectionBar({ selection, onReference, onAsk, onDone }: {
  selection: PdfSelection;
  onReference?: (picked: PdfSelection) => void | Promise<void>;
  onAsk?: (question: string, picked: PdfSelection) => Promise<void>;
  /** Called once a question has been asked, so the caller can drop the selection. */
  onDone: () => void;
}) {
  const [question, setQuestion] = useState("");
  const [sending, setSending] = useState(false);
  return (
    <div className="pdf-selection-bar" role="toolbar" aria-label="针对所选内容">
      <span className="pdf-selection-text" title={selection.text}>
        {selection.text.length > 28 ? `${selection.text.slice(0, 28)}…` : selection.text}
      </span>
      {onReference ? (
        <button type="button" className="viewer-chip" onClick={async () => onReference(selection)}>
          引用
        </button>
      ) : null}
      {onAsk ? (
        <>
          <input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="就这段提问…"
            aria-label="就所选内容提问"
          />
          <button
            type="button"
            className="viewer-chip primary"
            disabled={sending || !question.trim()}
            onClick={async () => {
              setSending(true);
              try {
                await onAsk(question.trim(), selection);
                setQuestion("");
                onDone();
              } finally {
                setSending(false);
              }
            }}
          >
            提问
          </button>
        </>
      ) : null}
    </div>
  );
}
