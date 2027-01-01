import { forwardRef, useEffect, useRef, useState } from "react";
import { UserRound, X } from "lucide-react";

export function canFocus(element) {
  if (!(element instanceof HTMLElement) || !element.isConnected || element.disabled || element.closest("[inert]")) return false;
  return element.checkVisibility
    ? element.checkVisibility({ visibilityProperty: true })
    : element.getClientRects().length > 0;
}

// The element that opened the outermost dialog, handed on when one dialog replaces another.
let dialogTrigger = null;

function restoreFocus(previous) {
  const heading = () => document.querySelector(".page-intro h1");
  let tries = 0;
  const attempt = () => {
    if (document.querySelector(".modal-backdrop")) return; // A follow-up dialog owns focus now.
    const active = document.activeElement;
    if (active && active !== document.body && active !== heading()) return; // Focus already moved on.
    if (canFocus(previous)) {
      previous.focus();
      return;
    }
    // A trigger disabled while the page refreshes comes back shortly; wait on the page heading.
    if (previous?.isConnected && previous.disabled && tries++ < 30) {
      heading()?.focus({ preventScroll: true });
      window.setTimeout(attempt, 100);
      return;
    }
    [document.querySelector(".menu-button"), heading()].find(canFocus)?.focus({ preventScroll: true });
  };
  window.requestAnimationFrame(attempt);
}

export function useDialogFocus(ref, onEscape) {
  // Captured during render, before the page behind the dialog becomes inert.
  const [previous] = useState(() => {
    const active = document.activeElement;
    if (active?.closest?.(".modal-backdrop")) return dialogTrigger;
    dialogTrigger = active;
    return active;
  });
  const escapeRef = useRef(onEscape);
  escapeRef.current = onEscape;
  useEffect(() => {
    const root = ref.current;
    const preferred = root?.querySelector("[data-autofocus]");
    // On a short display focusing a button below the fold can scroll the
    // account identities out of sight before the user can review them.
    const visible = preferred && preferred.getBoundingClientRect().bottom <= root.getBoundingClientRect().bottom;
    (visible ? preferred : root)?.focus({ preventScroll: true });
    if (root) root.scrollTop = 0;
    const onKey = (event) => {
      if (event.key === "Escape") escapeRef.current?.();
      if (event.key === "Tab") trapTab(event, root);
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      restoreFocus(previous);
    };
  }, [ref, previous]);
}

export function AppMark({ size = 24, className = "" }) {
  return (
    <svg className={`app-mark ${className}`} width={size} height={size} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <rect x="2.75" y="2.75" width="12.5" height="14.5" rx="3.25" fill="none" stroke="currentColor" strokeWidth="1.6" opacity="0.55" />
      <rect x="8.5" y="6.75" width="13" height="14.5" rx="3.25" fill="currentColor" />
      <path d="M11.9 14h5.6m-2.1-2.3 2.3 2.3-2.3 2.3" fill="none" stroke="var(--mark-contrast)" strokeWidth="1.7"
        strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export function Avatar({ label }) {
  const initial = label && /^[A-Za-z0-9]/.test(label) ? label[0].toUpperCase() : null;
  return (
    <span className="avatar" aria-hidden="true">
      {initial || <UserRound size={14} strokeWidth={2} />}
    </span>
  );
}

export const IconButton = forwardRef(function IconButton({ label, children, className = "", ...props }, ref) {
  return (
    <button ref={ref} type="button" className={`icon-button ${className}`} title={label} aria-label={label} {...props}>
      {children}
    </button>
  );
});

export function Toggle({ checked, onChange, label, disabled = false }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      className={`toggle ${checked ? "toggle-on" : ""}`}
      onClick={() => onChange(!checked)}
      disabled={disabled}
      aria-label={label}
      title={label}
    >
      <span />
    </button>
  );
}


export function trapTab(event, root) {
  const items = [...root.querySelectorAll("button, a[href], input, select, summary, [tabindex]")]
    .filter((node) => node.tabIndex >= 0 && canFocus(node));
  const first = items[0] || root;
  const last = items[items.length - 1] || root;
  if (event.shiftKey && (document.activeElement === first || document.activeElement === root)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

export function Dialog({ title, onClose, children, pending, name = "", label = title }) {
  const dialog = useRef(null);
  useDialogFocus(dialog, () => { if (!pending) onClose(); });
  return (
    <div className="modal-backdrop">
      <section className={`dialog form-dialog ${name}`} role="dialog" aria-modal="true" aria-label={label} tabIndex={-1} ref={dialog}>
        <div className="form-dialog-heading">
          <h2>{title}</h2>
          <IconButton label="关闭" onClick={onClose} disabled={pending}><X size={18} /></IconButton>
        </div>
        {children}
      </section>
    </div>
  );
}

// Keep the domain and the end of a long username visible when two accounts
// share the same prefix. The accessible name and title retain the whole address.
export function Address({ name }) {
  const at = name?.lastIndexOf("@") ?? -1;
  if (at < 1 || name.length <= 18) return name;
  const split = at > 12 ? at - 5 : at;
  return <span className="address" title={name}>
    <span>{name.slice(0, split)}</span><span>{name.slice(split)}</span>
  </span>;
}
