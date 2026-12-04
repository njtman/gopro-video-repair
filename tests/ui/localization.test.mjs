import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { en } from '../../apps/ui/locales/en.mjs';
import { fr as frCatalog, translated as fr } from '../../apps/ui/locales/fr.mjs';
import { es as esCatalog, translated as es } from '../../apps/ui/locales/es.mjs';
import { de as deCatalog, translated as de } from '../../apps/ui/locales/de.mjs';
import { detectLanguage, formatNumber, setLanguage, t } from '../../apps/ui/i18n.mjs';

const locales = { fr: [frCatalog, fr], es: [esCatalog, es], de: [deCatalog, de] };
const ignoredStaticText = new Set(['1', '2', '3', 'English', 'Français', 'Español', 'Deutsch',
  'GoPro Video Repair', 'Copyright (c) 2026 Jon Tancer']);
const placeholders = value => [...value.matchAll(/\{([A-Za-z0-9_]+)\}/g)].map(match => match[1]).sort();
const variants = value => typeof value === 'string' ? [value] : Object.values(value);
const decodeHTML = value => value.replace(/&amp;/g, '&').replace(/&middot;/g, '·')
  .replace(/&nbsp;/g, '\u00a0').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'");

test('each locale explicitly covers every English message key', () => {
  for (const [language, [catalog, translated]] of Object.entries(locales)) {
    assert.deepEqual(Object.keys(translated).sort(), Object.keys(en).sort(), `${language} keys differ from English`);
    assert.deepEqual(Object.keys(catalog).sort(), Object.keys(en).sort(), `${language} resolved catalog differs from English`);
  }
});

test('locale messages preserve every English placeholder', () => {
  for (const [language, [catalog]] of Object.entries(locales)) {
    for (const [key, source] of Object.entries(en)) {
      const target = catalog[key];
      assert.ok(target !== undefined, `${language} is missing ${key}`);
      assert.deepEqual(variants(target).map(placeholders), variants(source).map(placeholders), `${language} placeholders differ for ${key}`);
    }
  }
});

test('static HTML copy and accessible labels are cataloged', async () => {
  const html = await readFile(new URL('../../apps/ui/index.html', import.meta.url), 'utf8');
  for (const match of html.matchAll(/>([^<]+)</g)) {
    const source = decodeHTML(match[1]).replace(/\s+/g, ' ').trim();
    if (source && !ignoredStaticText.has(source)) assert.ok(Object.hasOwn(en, source), `index.html text is not cataloged: ${source}`);
  }
  for (const match of html.matchAll(/(?:aria-label|title|placeholder)="([^"]+)"/g)) {
    const source = decodeHTML(match[1]);
    assert.ok(Object.hasOwn(en, source), `index.html attribute is not cataloged: ${source}`);
  }
});

test('system language detection uses supported base tags and English fallback', () => {
  assert.equal(detectLanguage(['fr-CA', 'en-US']), 'fr');
  assert.equal(detectLanguage(['es-MX']), 'es');
  assert.equal(detectLanguage(['de_DE']), 'de');
  assert.equal(detectLanguage(['ja-JP']), 'en');
});

test('translation and number formatting follow the selected locale', () => {
  setLanguage('es');
  assert.equal(t('{count} video selected', { count: 2 }), '2 vídeos seleccionados');
  assert.equal(formatNumber(1234.5), '1234,5');
  setLanguage('system');
});
