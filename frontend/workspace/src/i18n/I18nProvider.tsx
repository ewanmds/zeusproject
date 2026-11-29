import {
  createContext,
  useContext,
  useEffect,
  type ReactNode,
} from "react";
import {
  defaultLocale,
  translate,
  type Locale,
  type TranslationKey,
  type TranslationParams,
} from "./dictionaries";

type I18nContextValue = {
  locale: Locale;
  t: (key: TranslationKey, params?: TranslationParams) => string;
};

const I18nContext = createContext<I18nContextValue | null>(null);

const value: I18nContextValue = {
  locale: defaultLocale,
  t: (key, params) => translate(defaultLocale, key, params),
};

export function I18nProvider({ children }: { children: ReactNode }) {
  useEffect(() => {
    document.documentElement.lang = defaultLocale;
  }, []);

  return (
    <I18nContext.Provider value={value}>{children}</I18nContext.Provider>
  );
}

export function useI18n(): I18nContextValue {
  const context = useContext(I18nContext);
  if (!context) {
    throw new Error("useI18n must be used within <I18nProvider>.");
  }
  return context;
}
