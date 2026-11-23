import { useEffect, useId, useRef, type ReactElement } from "react";

let sharedAnnouncer: HTMLDivElement | null = null;
let announceTimer: ReturnType<typeof setTimeout> | undefined;

function getAnnouncer(): HTMLDivElement {
  if (sharedAnnouncer && document.body.contains(sharedAnnouncer)) {
    return sharedAnnouncer;
  }
  const el = document.createElement("div");
  el.setAttribute("aria-live", "polite");
  el.className = "visually-hidden";
  document.body.append(el);
  sharedAnnouncer = el;
  return el;
}

function linkError(control: HTMLElement, errorId: string, shown: boolean): void {
  const existing = (control.getAttribute("aria-describedby") || "")
    .split(/\s+/)
    .filter((token) => token && token !== errorId);
  if (shown) {
    existing.push(errorId);
  }
  if (existing.length > 0) {
    control.setAttribute("aria-describedby", existing.join(" "));
  } else {
    control.removeAttribute("aria-describedby");
  }
}

function supportsUserInvalid(): boolean {
  try {
    return typeof CSS !== "undefined" && typeof CSS.supports === "function" && CSS.supports("selector(:user-invalid)");
  } catch {
    return false;
  }
}

type ControlElement = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;

interface FormFieldProps {
  label: string;
  hint?: string;
  errorText: string;
  children: (props: {
    id: string;
    "aria-describedby"?: string;
    "data-error": string;
    "aria-invalid": "false" | "true";
  }) => ReactElement;
}

export function FormField({ label, hint, errorText, children }: FormFieldProps) {
  const id = useId();
  const hintId = `${id}-hint`;
  const errorId = `${id}-error`;
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const control = container.querySelector<ControlElement>("input, textarea, select");
    if (!control) return;

    const nativeUserInvalid = supportsUserInvalid();
    let hasInteracted = false;
    let hasBlurred = false;
    let announced = false;

    const syncAria = (shouldAnnounce: boolean) => {
      let invalid = false;
      if (nativeUserInvalid) {
        try {
          invalid = control.matches(":user-invalid");
        } catch {
          invalid = !control.validity.valid && hasBlurred;
        }
      } else {
        invalid = (hasBlurred && !control.validity.valid);
        control.classList.toggle("user-invalid-fallback", invalid);
      }

      if (invalid) {
        control.setAttribute("aria-invalid", "true");
        linkError(control, errorId, true);
        if (shouldAnnounce && !announced) {
          announced = true;
          const announcer = getAnnouncer();
          clearTimeout(announceTimer);
          announcer.textContent = "";
          announceTimer = setTimeout(() => {
            announcer.textContent = `${label}: ${errorText}`;
          }, 500);
        }
      } else {
        control.setAttribute("aria-invalid", "false");
        linkError(control, errorId, false);
        announced = false;
      }
    };

    const onInput = () => {
      hasInteracted = true;
      if (hasBlurred || control.getAttribute("aria-invalid") === "true") {
        syncAria(false);
      }
    };
    const onBlur = () => {
      hasBlurred = true;
      if (hasInteracted || control.hasAttribute("required")) {
        syncAria(true);
      }
    };
    const onChange = () => {
      hasInteracted = true;
      hasBlurred = true;
      syncAria(true);
    };
    const onInvalid = () => {
      hasInteracted = true;
      hasBlurred = true;
      announced = true;
      syncAria(false);
    };

    syncAria(false);
    control.addEventListener("input", onInput);
    control.addEventListener("blur", onBlur);
    control.addEventListener("change", onChange);
    control.addEventListener("invalid", onInvalid);
    return () => {
      control.removeEventListener("input", onInput);
      control.removeEventListener("blur", onBlur);
      control.removeEventListener("change", onChange);
      control.removeEventListener("invalid", onInvalid);
    };
  }, [errorId, errorText, label]);

  return (
    <div className="field" ref={containerRef}>
      <label className="field-label" htmlFor={id}>
        {label}
      </label>
      {hint ? (
        <span id={hintId} className="field-hint">
          {hint}
        </span>
      ) : null}
      {children({
        id,
        ...(hint ? { "aria-describedby": hintId } : {}),
        "data-error": errorId,
        "aria-invalid": "false",
      })}
      <div id={errorId} className="error-msg">
        <span role="img" aria-label="Error">!</span> {errorText}
      </div>
    </div>
  );
}
