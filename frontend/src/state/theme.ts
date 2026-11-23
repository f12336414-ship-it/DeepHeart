import { useEffect, useState } from "react";

export type ThemePreference = "system" | "dark" | "light";

const STORAGE_KEY = "color-scheme";

export function readStoredTheme(): ThemePreference {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === "dark" || raw === "light") {
      return raw;
    }
  } catch {
    // Ignore storage restriction errors cleanly.
  }
  return "system";
}

export function applyThemePreference(pref: ThemePreference): void {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const content = pref === "system" ? "light dark" : pref;
  if (meta) {
    meta.setAttribute("content", content);
  }
  try {
    if (pref === "system") {
      localStorage.removeItem(STORAGE_KEY);
    } else {
      localStorage.setItem(STORAGE_KEY, pref);
    }
  } catch {
    // Theme still applies to <meta> when storage is blocked.
  }
}

export function getSystemPrefersDark(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

export function useThemePreference(): {
  preference: ThemePreference;
  systemDark: boolean;
  resolvedDark: boolean;
  setPreference: (next: ThemePreference) => void;
} {
  const [preference, setPreferenceState] = useState<ThemePreference>(readStoredTheme);
  const [systemDark, setSystemDark] = useState<boolean>(getSystemPrefersDark);

  useEffect(() => {
    applyThemePreference(preference);
  }, [preference]);

  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key === STORAGE_KEY || event.key === null) {
        const next = readStoredTheme();
        setPreferenceState(next);
        applyThemePreference(next);
      }
    };
    window.addEventListener("storage", onStorage);

    const media = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    const onMediaChange = (event: MediaQueryListEvent) => {
      setSystemDark(event.matches);
    };
    media?.addEventListener("change", onMediaChange);

    return () => {
      window.removeEventListener("storage", onStorage);
      media?.removeEventListener("change", onMediaChange);
    };
  }, []);

  const setPreference = (next: ThemePreference) => {
    applyThemePreference(next);
    setPreferenceState(next);
  };

  return {
    preference,
    systemDark,
    resolvedDark: preference === "system" ? systemDark : preference === "dark",
    setPreference,
  };
}
