import { Globe } from "lucide-react";
import { useI18n, type Locale } from "../state/i18n";

export function LanguageSwitcher() {
  const { locale, setLocale, t, locales } = useI18n();

  return (
    <label className="lang-switcher" title={t("settings.language")}>
      <Globe size={14} aria-hidden="true" />
      <select
        className="lang-switcher-select"
        aria-label={t("settings.languageSelectAria")}
        value={locale}
        onChange={(e) => setLocale(e.target.value as Locale)}
      >
        {locales.map((item) => (
          <option key={item.code} value={item.code}>
            {item.label}
          </option>
        ))}
      </select>
    </label>
  );
}
