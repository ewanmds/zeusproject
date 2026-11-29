import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Icon } from "../icons";

// Layro: educlopez/dialog — native focus trap, labelled content and safe focus return.
export function Dialog({
  title,
  children,
  onClose,
  wide = false,
  variant = "dialog",
  locked = false,
  closeLabel,
}: {
  title: string;
  children: ReactNode;
  onClose: () => void;
  wide?: boolean;
  variant?: "dialog" | "sheet" | "alert";
  locked?: boolean;
  closeLabel?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [closing, setClosing] = useState(false);
  const closeTimer = useRef<number | undefined>(undefined);
  useEffect(() => {
    const dialog = ref.current;
    const old = document.activeElement as HTMLElement | null;
    dialog?.showModal();
    return () => {
      window.clearTimeout(closeTimer.current);
      dialog?.close();
      if (old?.isConnected) old.focus({ preventScroll: true });
    };
  }, []);
  function dismiss() {
    if (locked || closeTimer.current !== undefined) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      onClose();
      return;
    }
    setClosing(true);
    closeTimer.current = window.setTimeout(onClose, 130);
  }
  return (
    <dialog
      ref={ref}
      data-closing={closing || undefined}
      className={
        "modal " +
        (wide ? "wide " : "") +
        (variant === "sheet" ? "zeus-sheet" : "")
      }
      aria-label={title}
      role={variant === "alert" ? "alertdialog" : undefined}
      data-layro={
        variant === "sheet"
          ? "preetsuthar17/sheet"
          : variant === "alert"
            ? "preetsuthar17/alert-dialog"
            : "educlopez/dialog"
      }
      onCancel={(e) => {
        e.preventDefault();
        dismiss();
      }}
      onClick={(e) => {
        const box = e.currentTarget.getBoundingClientRect();
        if (
          e.target === e.currentTarget &&
          (e.clientX < box.left ||
            e.clientX > box.right ||
            e.clientY < box.top ||
            e.clientY > box.bottom)
        )
          dismiss();
      }}
      onClickCapture={(e) => {
        if (closing) {
          e.preventDefault();
          e.stopPropagation();
        }
      }}
      onSubmitCapture={(e) => {
        if (closing) {
          e.preventDefault();
          e.stopPropagation();
        }
      }}
    >
      {variant === "sheet" && (
        <div className="sheet-handle" aria-hidden="true" />
      )}
      <div className="modal-head">
        <div>
          <h2>{title}</h2>
        </div>
        <button
          className="icon-btn"
          onClick={dismiss}
          disabled={locked}
          aria-label="Fermer"
        >
          <Icon name="close" />
        </button>
      </div>
      {children}
      {closeLabel && (
        <button type="button" className="button primary full" onClick={dismiss} disabled={locked}>
          {closeLabel}
        </button>
      )}
    </dialog>
  );
}
// Layro: preetsuthar17/sheet — edge panel with a single mounted form and focus trap.
export function Sheet(props: Omit<Parameters<typeof Dialog>[0], "variant">) {
  return <Dialog {...props} variant="sheet" />;
}
// Layro: preetsuthar17/alert-dialog — explicit confirmation for an important action.
export function AlertDialog(
  props: Omit<Parameters<typeof Dialog>[0], "variant">,
) {
  return <Dialog {...props} variant="alert" />;
}
export function useMobile() {
  const [mobile, setMobile] = useState(
    () => window.matchMedia("(max-width: 600px)").matches,
  );
  useEffect(() => {
    const query = window.matchMedia("(max-width: 600px)");
    const change = () => setMobile(query.matches);
    query.addEventListener("change", change);
    return () => query.removeEventListener("change", change);
  }, []);
  return mobile;
}
// Layro: ncdai/apple-accordion — controlled progressive disclosure with stateful content.
export function ResponsiveOptions({
  summary,
  children,
}: {
  summary: ReactNode;
  children: ReactNode;
}) {
  const mobile = useMobile();
  const [open, setOpen] = useState(false);
  if (mobile)
    return (
      <>
        <button
          className="advanced options-trigger"
          onClick={() => setOpen(true)}
        >
          {summary}
        </button>
        {open && (
          <Sheet
            title="Options de session"
            closeLabel="Terminer les réglages"
            onClose={() => setOpen(false)}
          >
            {children}
          </Sheet>
        )}
      </>
    );
  return (
    <details
      className="advanced zeus-accordion"
      open={open}
      onToggle={(e) => setOpen(e.currentTarget.open)}
      data-layro="ncdai/apple-accordion"
    >
      <summary>{summary}</summary>
      {children}
    </details>
  );
}
