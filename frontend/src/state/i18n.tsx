import { useCallback, useSyncExternalStore } from "react";
import { MESSAGES, SUPPORTED_LOCALES, type Locale, type MessageKey } from "./locales";

export { SUPPORTED_LOCALES, type Locale, type MessageKey };

const STORAGE_KEY = "deepheart.locale";
const VALID_LOCALES = new Set<string>(SUPPORTED_LOCALES.map((item) => item.code));

export function isSupportedLocale(value: unknown): value is Locale {
  return typeof value === "string" && VALID_LOCALES.has(value);
}

export function readStoredLocale(): Locale {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (isSupportedLocale(raw)) {
      return raw;
    }
  } catch {
    // Ignore storage restriction errors.
  }
  return "zh-CN";
}

let currentLocale: Locale = readStoredLocale();
const listeners = new Set<() => void>();

function syncDocumentLang(locale: Locale): void {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = locale;
  }
}

syncDocumentLang(currentLocale);

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key === STORAGE_KEY || event.key === null) {
      const next = readStoredLocale();
      if (next !== currentLocale) {
        currentLocale = next;
        syncDocumentLang(next);
        listeners.forEach((cb) => cb());
      }
    }
  });
}

export function getLocale(): Locale {
  return currentLocale;
}

export function setLocale(next: Locale): void {
  if (!isSupportedLocale(next)) return;
  try {
    localStorage.setItem(STORAGE_KEY, next);
  } catch {
    // Ignore storage quota or sandbox errors.
  }
  syncDocumentLang(next);
  if (next !== currentLocale) {
    currentLocale = next;
    listeners.forEach((cb) => cb());
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function translate(locale: Locale, key: MessageKey, vars?: Record<string, string | number>): string {
  const dict = MESSAGES[locale] ?? MESSAGES["zh-CN"];
  let template = dict[key] ?? MESSAGES["zh-CN"][key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      template = template.replaceAll(`{${k}}`, String(v));
    }
  }
  return template;
}

export function useI18n(): {
  locale: Locale;
  setLocale: (next: Locale) => void;
  t: (key: MessageKey, vars?: Record<string, string | number>) => string;
  locales: typeof SUPPORTED_LOCALES;
} {
  const locale = useSyncExternalStore<Locale>(subscribe, getLocale, (): Locale => "zh-CN");
  const t = useCallback(
    (key: MessageKey, vars?: Record<string, string | number>) => translate(locale, key, vars),
    [locale],
  );
  return {
    locale,
    setLocale,
    t,
    locales: SUPPORTED_LOCALES,
  };
}
