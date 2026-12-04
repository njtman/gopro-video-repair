import { en } from './locales/en.mjs';
import { fr } from './locales/fr.mjs';
import { es } from './locales/es.mjs';
import { de } from './locales/de.mjs';

export const STORAGE_KEY = 'gopro-recovery-language-v1';
export const SUPPORTED_LANGUAGES = Object.freeze(['en', 'fr', 'es', 'de']);
export const catalogs = Object.freeze({ en, fr, es, de });
const staticTextNodes = [];
const staticAttributes = [];
const localizableAttributes = ['aria-label', 'title', 'placeholder'];

function supported(value) {
  const base = String(value || '').toLowerCase().split(/[-_]/, 1)[0];
  return SUPPORTED_LANGUAGES.includes(base) ? base : 'en';
}

export function detectLanguage(preferences = globalThis.navigator?.languages?.length
  ? globalThis.navigator.languages : [globalThis.navigator?.language || 'en']) {
  for (const preference of preferences || []) {
    const language = supported(preference);
    if (language !== 'en' || /^en(?:[-_]|$)/i.test(String(preference || ''))) return language;
  }
  return 'en';
}

let current = detectLanguage();
let selection = 'system';
let initialized = false;

function storage() {
  try { return globalThis.localStorage; } catch { return null; }
}

function localizedValue(key, language = current, values = {}) {
  let value = catalogs[language]?.[key] ?? en[key] ?? key;
  if (value && typeof value === 'object') {
    const category = new Intl.PluralRules(language).select(Number(values.count));
    value = value[category] ?? value.other ?? en[key]?.other ?? key;
  }
  return String(value).replace(/\{([A-Za-z0-9_]+)\}/g, (_match, name) => {
    const replacement = values[name];
    if (typeof replacement === 'number') return formatNumber(replacement, {}, language);
    return replacement === undefined || replacement === null ? '' : String(replacement);
  });
}

export function t(key, values = {}) { return localizedValue(key, current, values); }

export function formatNumber(value, options = {}, language = current) {
  return new Intl.NumberFormat(language, options).format(value);
}

export function formatDuration(seconds) {
  return new Intl.NumberFormat(current, { style: 'unit', unit: 'second', unitDisplay: 'short', maximumFractionDigits: 2 }).format(seconds);
}

export function formatGiB(bytes) {
  return `${formatNumber(bytes / 1024 ** 3, { maximumFractionDigits: 1 })} GiB`;
}

function captureStaticCopy(document) {
  if (staticTextNodes.length) return;
  const walker = document.createTreeWalker(document, globalThis.NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement?.closest('script,style,noscript,textarea,pre')) continue;
    const original = node.nodeValue || '';
    const source = original.trim();
    if (source && Object.hasOwn(en, source)) staticTextNodes.push({ node, original, source });
  }
  for (const element of document.querySelectorAll('[aria-label],[title],[placeholder]')) {
    for (const attribute of localizableAttributes) {
      const source = element.getAttribute(attribute);
      if (source && Object.hasOwn(en, source)) staticAttributes.push({ element, attribute, source });
    }
  }
}

function apply(document = globalThis.document) {
  current = selection === 'system' ? detectLanguage() : selection;
  if (!document) return;
  captureStaticCopy(document);
  document.documentElement.lang = current;
  for (const { node, original, source } of staticTextNodes) {
    const leading = original.match(/^\s*/)?.[0] || '';
    const trailing = original.match(/\s*$/)?.[0] || '';
    node.nodeValue = leading + t(source) + trailing;
  }
  for (const { element, attribute, source } of staticAttributes) {
    element.setAttribute(attribute, t(source));
  }
  for (const element of document.querySelectorAll('[data-i18n]')) {
    element.textContent = t(element.dataset.i18n);
  }
  for (const element of document.querySelectorAll('[data-i18n-aria-label]')) {
    element.setAttribute('aria-label', t(element.dataset.i18nAriaLabel));
  }
  for (const element of document.querySelectorAll('[data-i18n-title]')) {
    element.setAttribute('title', t(element.dataset.i18nTitle));
  }
  for (const element of document.querySelectorAll('[data-i18n-placeholder]')) {
    element.setAttribute('placeholder', t(element.dataset.i18nPlaceholder));
  }
  const selector = document.getElementById('language-select');
  if (selector) selector.value = selection;
  if (typeof globalThis.Event === 'function') globalThis.dispatchEvent?.(new globalThis.Event('gopro-language-change'));
}

export function setLanguage(value) {
  selection = SUPPORTED_LANGUAGES.includes(value) ? value : 'system';
  try { storage()?.setItem(STORAGE_KEY, selection); } catch { /* Translation still applies for this window. */ }
  apply();
  return current;
}

export function getLanguage() { return current; }
export function getLanguageSelection() { return selection; }

export function initI18n(document = globalThis.document) {
  if (!document) return current;
  if (!initialized) {
    initialized = true;
    try {
      const saved = storage()?.getItem(STORAGE_KEY);
      selection = SUPPORTED_LANGUAGES.includes(saved) ? saved : 'system';
    } catch { selection = 'system'; }
    globalThis.addEventListener?.('storage', event => {
      if (event.key === STORAGE_KEY || event.key === null) {
        selection = SUPPORTED_LANGUAGES.includes(event.newValue) ? event.newValue : 'system';
        apply();
      }
    });
    globalThis.navigator?.addEventListener?.('languagechange', () => {
      if (selection === 'system') apply();
    });
  }
  const selector = document.getElementById('language-select');
  if (selector && !selector.dataset.i18nBound) {
    selector.dataset.i18nBound = 'true';
    selector.addEventListener('change', () => setLanguage(selector.value));
  }
  apply(document);
  return current;
}

globalThis.goproI18n = Object.freeze({ t, formatNumber, formatDuration, formatGiB, getLanguage });
